(() => {
  const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });

  function timestamp(raw) {
    const millis = Date.parse(raw);
    // Date.parse keeps only the first three fractional digits. Stored
    // interaction timestamps can have six.
    const fraction = raw.match(/T\d{2}:\d{2}:\d{2}\.\d{3}(\d+)/)?.[1];
    return fraction ? millis + Number('0.' + fraction) : millis;
  }

  function sortValue(cell, kind) {
    const raw = (cell.dataset.sortValue ?? cell.textContent).trim();
    if (!raw) return null;
    if (kind === 'text') return raw;
    const value = kind === 'date' ? timestamp(raw) : Number(raw);
    return Number.isFinite(value) ? value : null;
  }

  function compare(left, right, direction) {
    if (left === null || right === null) return Number(left === null) - Number(right === null);
    const order = typeof left === 'string' ? collator.compare(left, right) : left - right;
    return direction === 'ascending' ? order : -order;
  }

  document.querySelectorAll('table[data-sort-table]').forEach(table => {
    const body = table.tBodies[0];
    const rows = Array.from(body.rows).filter(row => !row.hasAttribute('data-sort-fixed'));
    const headers = Array.from(table.tHead.rows[0].cells).filter(header => header.dataset.sortType);
    for (const header of headers) {
      const trigger = header.querySelector('[data-sort-trigger]');
      trigger.classList.replace('hidden', 'inline-flex');
      header.querySelector('[data-sort-label]').hidden = true;

      trigger.addEventListener('click', () => {
        const kind = header.dataset.sortType;
        const current = header.getAttribute('aria-sort');
        const direction = current === 'ascending' || (current === null && kind !== 'text')
          ? 'descending' : 'ascending';
        const ordered = rows.map((row, index) => ({ row, index, value: sortValue(row.cells[header.cellIndex], kind) }));
        ordered.sort((a, b) => compare(a.value, b.value, direction) || a.index - b.index);
        for (const { row } of ordered) body.append(row);

        for (const other of headers) {
          const active = other === header;
          if (active) other.setAttribute('aria-sort', direction);
          else other.removeAttribute('aria-sort');
          other.classList.toggle('text-red-800', active);
          other.classList.toggle('text-slate-600', !active);
          other.querySelector('[data-sort-icon]').textContent = active ? (direction === 'ascending' ? '↑' : '↓') : '↕';
        }
      });
    }
  });
})();
