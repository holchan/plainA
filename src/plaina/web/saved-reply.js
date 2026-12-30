function replySnapshot(reply) {
  if (!reply || typeof reply.reply_id !== 'string' || !reply.reply_id
      || typeof reply.caption !== 'string' || !reply.caption
      || !Array.isArray(reply.choices)) {
    throw new TypeError('A saved reply needs an id, caption and choices.');
  }
  const labels = new Set();
  const choices = reply.choices.map(choice => {
    const capture = choice?.capture;
    if (typeof choice?.label !== 'string' || !choice.label || labels.has(choice.label)
        || typeof choice.text !== 'string' || !capture
        || typeof capture.workspace !== 'string' || !capture.workspace
        || typeof capture.object !== 'string' || !capture.object
        || Object.keys(capture).some(key => !['workspace', 'object'].includes(key))) {
      throw new TypeError('Each choice needs a unique label, text and FileStore capture Ref.');
    }
    labels.add(choice.label);
    return Object.freeze({ label: choice.label, text: choice.text });
  });
  return Object.freeze({ reply_id: reply.reply_id, caption: reply.caption, choices });
}

export function createSavedReplyView({ document = globalThis.document, reply, onSelect }) {
  if (typeof onSelect !== 'function') throw new TypeError('A selection callback is required.');
  const saved = replySnapshot(reply);
  const root = document.createElement('article');
  root.className = 'plaina-saved-reply';
  root.setAttribute('aria-label', saved.caption);
  const caption = document.createElement('p');
  caption.className = 'plaina-saved-reply-caption';
  caption.textContent = saved.caption;
  const details = document.createElement('details');
  const summary = document.createElement('summary');
  summary.textContent = 'Choices (' + saved.choices.length + ')';
  const list = document.createElement('ol');
  const status = document.createElement('p');
  status.className = 'plaina-saved-reply-status';
  status.setAttribute('role', 'status');
  const events = new (document.defaultView.AbortController)();
  const controls = [];
  let destroyed = false;
  let pending = false;
  let uncertain = false;
  for (const choice of saved.choices) {
    const item = document.createElement('li');
    const label = document.createElement('strong');
    label.textContent = choice.label;
    const text = document.createElement('pre');
    text.textContent = choice.text;
    const choose = document.createElement('button');
    choose.type = 'button';
    choose.textContent = 'Choose ' + choice.label;
    choose.setAttribute('aria-pressed', 'false');
    controls.push(choose);
    choose.addEventListener('click', async () => {
      if (destroyed || pending || uncertain || !root.isConnected) return;
      pending = true;
      for (const control of controls) control.disabled = true;
      status.textContent = 'Selecting ' + choice.label + '…';
      const selection = Object.freeze({ reply_id: saved.reply_id, label: choice.label });
      const notifyHost = async () => onSelect(selection);
      const [result] = await Promise.allSettled([notifyHost()]);
      pending = false;
      if (result.status === 'rejected') {
        uncertain = true;
        if (!destroyed) {
          status.textContent = 'Selection not confirmed. Check with the host before choosing again.';
        }
        root.dispatchEvent(new document.defaultView.CustomEvent('selectionerror', {
          detail: Object.freeze({ selection, error: result.reason }),
        }));
      } else if (!destroyed) {
        for (const control of controls) control.setAttribute('aria-pressed', String(control === choose));
        status.textContent = 'Selected ' + choice.label + '.';
        for (const control of controls) control.disabled = false;
      }
    }, { signal: events.signal });
    item.append(label, text, choose);
    list.append(item);
  }
  if (!saved.choices.length) status.textContent = 'No named choices in this reading.';
  details.append(summary, list);
  root.append(caption, details, status);
  return Object.freeze({
    element: root,
    destroy() {
      destroyed = true;
      events.abort();
      for (const control of controls) control.disabled = true;
      root.remove();
    },
  });
}
