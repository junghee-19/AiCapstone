"""L298N conveyor and active-low E18-D80NK sensor control."""

from __future__ import annotations

import logging
from pathlib import Path
import threading
import time
from typing import Optional

from config.settings import settings

logger = logging.getLogger(__name__)


class ConveyorController:
    """Drive one PCB to the sensor and apply the calibrated position correction."""

    def __init__(self) -> None:
        try:
            import lgpio
            from gpiozero import Button, DigitalOutputDevice, PWMOutputDevice
            from gpiozero.pins.lgpio import LGPIOFactory, LGPIOPin
        except ImportError as exc:
            raise RuntimeError(
                "gpiozero 또는 lgpio가 설치되지 않아 컨베이어를 초기화할 수 없습니다."
            ) from exc

        self._lock = threading.RLock()
        self._detected = threading.Event()
        self._cancelled = threading.Event()
        self._closed = False
        self._motor_running = False
        self._pin_factory = None
        self._in3 = None
        self._in4 = None
        self._enb = None
        self._sensor = None

        errors: list[str] = []
        for chip in self._gpio_chip_candidates():
            try:
                # gpiozero 2.0.1은 Pi 5에서 전달한 chip 번호를 revision 기반 값으로
                # 다시 덮어쓰는 버그가 있다. 베이스 초기화 후 lgpio를 직접 열어 우회한다.
                factory = LGPIOFactory.__new__(LGPIOFactory)
                LGPIOFactory.__bases__[0].__init__(factory)
                factory._handle = lgpio.gpiochip_open(chip)
                factory._chip = chip
                factory.pin_class = LGPIOPin
                self._pin_factory = factory
                self._in3 = DigitalOutputDevice(
                    settings.CONVEYOR_IN3_PIN, initial_value=False, pin_factory=factory
                )
                self._in4 = DigitalOutputDevice(
                    settings.CONVEYOR_IN4_PIN, initial_value=False, pin_factory=factory
                )
                self._enb = PWMOutputDevice(
                    settings.CONVEYOR_ENB_PIN,
                    frequency=settings.CONVEYOR_PWM_FREQUENCY,
                    initial_value=0,
                    pin_factory=factory,
                )
                self._sensor = Button(
                    settings.CONVEYOR_SENSOR_PIN,
                    pull_up=True,
                    bounce_time=settings.CONVEYOR_SENSOR_BOUNCE_SEC,
                    pin_factory=factory,
                )
                logger.info("[컨베이어] /dev/gpiochip%d 사용", chip)
                break
            except Exception as exc:
                errors.append(f"gpiochip{chip}: {exc}")
                self._close_gpio_devices()

        if self._pin_factory is None or self._sensor is None:
            available = ", ".join(p.name for p in Path("/dev").glob("gpiochip*")) or "없음"
            raise RuntimeError(
                f"사용 가능한 GPIO chip을 열지 못했습니다 (장치: {available}; 오류: {'; '.join(errors)})"
            )
        self._sensor.when_pressed = self._object_detected
        self._sensor.when_released = self._object_cleared

        logger.info(
            "[컨베이어] GPIO 초기화 — IN3=%d, IN4=%d, ENB=%d, SENSOR=%d",
            settings.CONVEYOR_IN3_PIN,
            settings.CONVEYOR_IN4_PIN,
            settings.CONVEYOR_ENB_PIN,
            settings.CONVEYOR_SENSOR_PIN,
        )

    @staticmethod
    def _gpio_chip_candidates() -> list[int]:
        if settings.CONVEYOR_GPIO_CHIP is not None:
            return [settings.CONVEYOR_GPIO_CHIP]

        chips: list[tuple[int, bool]] = []
        for device in Path("/dev").glob("gpiochip*"):
            suffix = device.name.removeprefix("gpiochip")
            if not suffix.isdigit():
                continue
            chip = int(suffix)
            label_path = Path("/sys/class/gpio") / device.name / "label"
            try:
                label = label_path.read_text(encoding="utf-8").strip().lower()
            except OSError:
                label = ""
            # Pi 5 RP1 또는 이전 Pi의 SoC pinctrl을 우선한다.
            preferred = "rp1" in label or "pinctrl-bcm" in label
            chips.append((chip, preferred))
        # Pi 4 및 최신 Pi 5 커널은 chip0, 이전 Pi 5 커널은 chip4가 40핀 헤더다.
        # 그 뒤에만 label 기반 후보와 보조 컨트롤러를 시도한다.
        return [
            chip
            for chip, _ in sorted(
                chips,
                key=lambda item: (
                    0 if item[0] == 0 else 1 if item[0] == 4 else 2 if item[1] else 3,
                    item[0],
                ),
            )
        ]

    def _close_gpio_devices(self) -> None:
        for name in ("_sensor", "_enb", "_in3", "_in4"):
            device = getattr(self, name, None)
            if device is not None:
                try:
                    device.close()
                except Exception:
                    pass
                setattr(self, name, None)
        if self._pin_factory is not None:
            try:
                self._pin_factory.close()
            except Exception:
                pass
            self._pin_factory = None

    @property
    def sensor_pressed(self) -> bool:
        return bool(self._sensor.is_pressed)

    @property
    def motor_running(self) -> bool:
        return self._motor_running

    def _motor_off(self) -> None:
        self._enb.value = 0
        self._in3.off()
        self._in4.off()
        self._motor_running = False

    def stop(self, reason: str = "") -> None:
        with self._lock:
            self._motor_off()
        logger.info("[컨베이어] 정지%s", f" — {reason}" if reason else "")

    def cancel_cycle(self) -> None:
        """Interrupt a sensor wait and leave every motor output low."""
        self._cancelled.set()
        self._detected.set()
        self.stop("자동 검사 중지")

    def _object_detected(self) -> None:
        logger.info("[컨베이어] 센서 물체 감지")
        # Callback context에서 먼저 모터를 끈 뒤 대기 중인 검사 루프를 깨운다.
        self.stop("IR 센서 물체 감지")
        self._detected.set()

    def _object_cleared(self) -> None:
        logger.info("[컨베이어] 센서 물체 해제")

    def _start(self) -> None:
        if not 0.0 <= settings.CONVEYOR_SPEED <= 1.0:
            raise RuntimeError("CONVEYOR_SPEED는 0.0~1.0 범위여야 합니다.")
        if self.sensor_pressed:
            self.stop("시작 전 센서에 물체가 감지됨")
            raise RuntimeError("센서 위치에 PCB가 남아 있어 컨베이어를 시작할 수 없습니다.")

        with self._lock:
            # 사용자가 제공한 진행 방향: IN3=HIGH, IN4=LOW
            self._in3.on()
            self._in4.off()
            self._enb.value = 1.0
            self._motor_running = True

        boost_deadline = time.monotonic() + settings.CONVEYOR_START_BOOST_SEC
        while time.monotonic() < boost_deadline:
            if self._cancelled.is_set() or self._detected.is_set():
                self.stop("시동 중 정지 요청")
                return
            time.sleep(0.01)

        with self._lock:
            if not self._cancelled.is_set() and not self._detected.is_set():
                self._enb.value = settings.CONVEYOR_SPEED
                logger.info("[컨베이어] 이동 중 — 속도 %.0f%%", settings.CONVEYOR_SPEED * 100)

    def _correct_position(self) -> None:
        """Stop, reverse for the calibrated duration, then stop again."""
        self.stop("위치 보정 준비")
        if self._cancelled.wait(settings.CONVEYOR_DIRECTION_CHANGE_DELAY_SEC):
            return

        with self._lock:
            # 사용자가 제공한 위치 보정 방향: IN3=LOW, IN4=HIGH
            self._in3.off()
            self._in4.on()
            self._enb.value = settings.CONVEYOR_CORRECTION_SPEED
            self._motor_running = True

        self._cancelled.wait(settings.CONVEYOR_CORRECTION_TIME_SEC)
        self.stop("위치 보정 완료")

    def move_to_reject_position(self) -> bool:
        """Move a failed PCB backward to the operator inspection position."""
        if self._closed or self._cancelled.is_set():
            return False
        self.stop("불량 기판 배출 준비")
        if self._cancelled.wait(settings.CONVEYOR_DIRECTION_CHANGE_DELAY_SEC):
            return False

        with self._lock:
            # 위치 보정과 같은 후진 방향으로 약 17cm 이동한다.
            self._in3.off()
            self._in4.on()
            self._enb.value = settings.CONVEYOR_REJECT_SPEED
            self._motor_running = True
        logger.info(
            "[컨베이어] 불량 기판 후진 — 속도 %.0f%%, %.3f초",
            settings.CONVEYOR_REJECT_SPEED * 100,
            settings.CONVEYOR_REJECT_TIME_SEC,
        )
        self._cancelled.wait(settings.CONVEYOR_REJECT_TIME_SEC)
        self.stop("불량 기판 작업자 확인 위치 도착")
        return not self._cancelled.is_set()

    def move_until_positioned(self) -> bool:
        """Block until sensor detection, motor stop, and correction complete."""
        if self._closed:
            raise RuntimeError("컨베이어 GPIO가 이미 종료되었습니다.")
        self._cancelled.clear()
        self._detected.clear()
        self._start()

        while not self._detected.wait(0.1):
            if self._cancelled.is_set():
                return False
        if self._cancelled.is_set():
            return False

        self._correct_position()
        return not self._cancelled.is_set()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.cancel_cycle()
        self._close_gpio_devices()
        logger.info("[컨베이어] GPIO 자원 해제 완료")


_controller: Optional[ConveyorController] = None
_controller_lock = threading.Lock()


def get_conveyor_controller() -> ConveyorController:
    global _controller
    with _controller_lock:
        if _controller is None:
            try:
                _controller = ConveyorController()
            except Exception as exc:
                logger.exception("[컨베이어] GPIO 초기화 실패")
                raise RuntimeError(f"컨베이어 GPIO 초기화 실패: {exc}") from exc
        return _controller


def close_conveyor_controller() -> None:
    global _controller
    with _controller_lock:
        if _controller is not None:
            _controller.close()
            _controller = None


def cancel_conveyor_cycle() -> None:
    """Cancel only when the singleton already exists; never initialize GPIO here."""
    with _controller_lock:
        if _controller is not None:
            _controller.cancel_cycle()
