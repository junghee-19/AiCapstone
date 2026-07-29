(() => {
  const $ = (id) => document.getElementById(id)
  const list = $('image-list')
  const selected = new Set()
  let images = []

  const formatBytes = (value) => value < 1024 * 1024
    ? `${(value / 1024).toFixed(1)} KB`
    : `${(value / 1024 / 1024).toFixed(1)} MB`

  const loadImages = async () => {
    const params = new URLSearchParams({ order: $('sort-order').value })
    if ($('from-date').value) params.set('from', $('from-date').value)
    if ($('to-date').value) params.set('to', $('to-date').value)
    const response = await fetch(`/edge/dataset/images?${params}`, { cache: 'no-store' })
    if (!response.ok) throw new Error('이미지 목록 조회 실패')
    images = await response.json()
    selected.clear()
    render()
  }

  const render = () => {
    list.replaceChildren(...images.map((image) => {
      const row = document.createElement('tr')
      const checked = selected.has(image.name)
      row.innerHTML = `
        <td><input class="image-check" type="checkbox" ${checked ? 'checked' : ''}></td>
        <td></td><td></td><td>${formatBytes(image.sizeBytes)}</td>
        <td><a href="${image.downloadUrl}" download>개별 다운로드</a></td>`
      row.children[1].textContent = image.filename
      row.children[2].textContent = new Date(image.createdAt).toLocaleString('ko-KR')
      row.querySelector('.image-check').addEventListener('change', (event) => {
        if (event.target.checked) selected.add(image.name)
        else selected.delete(image.name)
        updateSummary()
      })
      return row
    }))
    updateSummary()
  }

  const updateSummary = () => {
    $('summary').textContent = `조회 ${images.length}장 · 선택 ${selected.size}장`
    $('download-selected').disabled = selected.size === 0
  }

  $('capture').addEventListener('click', async () => {
    const count = Math.max(1, Math.min(200, Number($('capture-count').value) || 1))
    const interval = Math.max(0.1, Math.min(60, Number($('capture-interval').value) || 0.1))
    $('capture').disabled = true
    $('capture-status').textContent = `${count}장 촬영 중...`
    try {
      const response = await fetch(`/edge/dataset/capture?count=${count}&interval=${interval}`, { method: 'POST' })
      if (!response.ok) throw new Error('촬영 실패')
      $('capture-status').textContent = `${count}장 촬영 완료`
      await loadImages()
    } catch (error) {
      $('capture-status').textContent = error.message
    } finally {
      $('capture').disabled = false
    }
  })

  $('refresh').addEventListener('click', () => loadImages().catch((error) => {
    $('summary').textContent = error.message
  }))
  $('sort-order').addEventListener('change', () => $('refresh').click())
  $('select-all').addEventListener('click', () => {
    if (selected.size === images.length) selected.clear()
    else images.forEach((image) => selected.add(image.name))
    render()
  })
  $('download-selected').addEventListener('click', async () => {
    const response = await fetch('/edge/dataset/archive', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ files: [...selected] }),
    })
    if (!response.ok) return
    const blob = await response.blob()
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `label-images-${new Date().toISOString().slice(0, 10)}.zip`
    anchor.click()
    URL.revokeObjectURL(url)
  })

  loadImages().catch((error) => { $('summary').textContent = error.message })
})()
