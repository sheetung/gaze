const root = document.documentElement;
const theme = document.querySelector('#theme');
const hero = document.querySelector('.hero .shot');
const preview = document.querySelector('#preview .shot');
const modes = document.querySelectorAll('[data-mode]');
const dialog = document.querySelector('dialog');

// Browsers can keep painting the previous bitmap while a new src loads.
// A detached request can only reveal its own image, even after rapid switches.
function setShot(container, src, alt, capture) {
  const current = container.querySelector('img');
  if (current.getAttribute('src') === src) return;
  const next = new Image();
  next.alt = alt;
  next.dataset.capture = capture;
  next.fetchPriority = 'high';
  next.src = src;
  current.replaceWith(next);
  if (next.complete && next.naturalWidth) return;
  next.className = 'pending';
  const reveal = () => next.classList.remove('pending');
  next.decode().then(reveal, reveal);
}

function showReport(mode) {
  setShot(hero, './images/report-' + mode + '.png', mode === 'dark' ? '深色观看日报' : '浅色观看日报', mode);
  modes.forEach(btn => btn.setAttribute('aria-pressed', btn.dataset.mode === mode));
}

function showPreview(btn) {
  const name = btn.dataset.image;
  const themed = name === 'report' || name === 'report-items';
  const file = themed ? name + '-' + root.dataset.theme : name;
  setShot(preview, './images/' + file + '.png', btn.textContent, themed ? root.dataset.theme : 'light');
  document.querySelector('figcaption').textContent = btn.dataset.caption;
}

function initTabs(list) {
  const section = list.closest('section');
  const tabs = [...list.children];
  const panels = section.querySelectorAll('[role=tabpanel]');
  panels.forEach((panel, i) => {
    panel.id = section.id + '-panel-' + i;
    panel.tabIndex = 0;
  });
  function select(tab) {
    const current = tabs.indexOf(tab);
    tabs.forEach(btn => {
      btn.setAttribute('aria-selected', btn === tab);
      btn.tabIndex = btn === tab ? 0 : -1;
    });
    panels.forEach((panel, i) => {
      panel.hidden = panels.length > 1 && current !== i;
      if (!panel.hidden) panel.setAttribute('aria-labelledby', tab.id);
    });
    if (tab.dataset.image) showPreview(tab);
  }
  tabs.forEach((tab, i) => {
    tab.id = section.id + '-tab-' + i;
    tab.setAttribute('role', 'tab');
    tab.setAttribute('aria-controls', (panels[i] || panels[0]).id);
    tab.onclick = () => select(tab);
    tab.onkeydown = event => {
      const index = {ArrowLeft:i-1, ArrowRight:i+1, Home:0, End:tabs.length-1}[event.key];
      if (index === undefined) return;
      event.preventDefault();
      const target = tabs[(index + tabs.length) % tabs.length];
      target.focus();
      select(target);
    };
  });
  select(tabs[0]);
}

document.querySelectorAll('[role=tablist]').forEach(initTabs);
modes.forEach(btn => btn.onclick = () => setTheme(btn.dataset.mode));
function syncTheme() {
  const dark = root.dataset.theme === 'dark';
  theme.querySelector('use').setAttribute('href', dark ? '#sun' : '#moon');
  theme.title = dark ? '切换到浅色' : '切换到深色';
  showReport(root.dataset.theme);
  showPreview(document.querySelector('#preview [aria-selected=true]'));
  drawWaves();
}
function setTheme(mode) {
  root.dataset.theme = mode;
  try { localStorage.setItem('gaze-theme', mode); } catch {}
  syncTheme();
}
theme.onclick = () => setTheme(root.dataset.theme === 'dark' ? 'light' : 'dark');

document.querySelectorAll('.shot, .expand').forEach(btn => {
  btn.onclick = () => {
    const source = btn.closest('section').querySelector('img');
    setShot(dialog, source.getAttribute('src'), source.alt, source.dataset.capture);
    dialog.querySelector('img').classList.remove('full');
    dialog.showModal();
    dialog.scrollTo(0, 0);
  };
});
dialog.onclick = event => {
  if (event.target.matches('img')) event.target.classList.toggle('full');
  else dialog.close();
};

document.querySelectorAll('pre').forEach(block => {
  const code = block.querySelector('code');
  const copy = document.createElement('button');
  copy.textContent = '复制';
  copy.setAttribute('aria-live', 'polite');
  let reset;
  copy.onclick = async () => {
    clearTimeout(reset);
    try {
      await navigator.clipboard.writeText(code.textContent);
      copy.textContent = '已复制 ✓';
    } catch {
      const range = document.createRange();
      range.selectNodeContents(code);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      copy.textContent = document.execCommand('copy') ? '已复制 ✓' : '已选中，请手动复制';
    }
    reset = setTimeout(() => copy.textContent = '复制', 2200);
  };
  block.append(copy);
});

// Draw a static field of sampled waves, leaving the headline clear.
const canvas = document.querySelector('canvas');
function drawWaves() {
  const {clientWidth:w, clientHeight:h} = canvas;
  const scale = Math.min(devicePixelRatio, 2);
  canvas.width = w * scale;
  canvas.height = h * scale;
  const ctx = canvas.getContext('2d');
  ctx.scale(scale, scale);
  const dark = root.dataset.theme === 'dark';
  const gradient = ctx.createLinearGradient(0, 0, w, 0);
  gradient.addColorStop(0, dark ? '#ff80ac' : '#df4d86');
  gradient.addColorStop(.48, '#cf89ee');
  gradient.addColorStop(1, dark ? '#9195ff' : '#6965da');
  ctx.fillStyle = gradient;
  const base = document.querySelector('.window').offsetTop;
  let seed = 19;
  const random = () => (seed = seed * 16807 % 2147483647) / 2147483647;
  for (let i = 0; i < w / 3; i++) {
    const x = random() * w;
    const y = random() * base * 1.3;
    const size = random() ** 4 * 2 + .6;
    ctx.globalAlpha = random() * Math.abs(x / w - .5) * 1.55;
    ctx.fillRect(x, y, size, size);
  }
  const amplitude = Math.min(1, w / 950);
  for (let row = 0; row < 64; row++) {
    const t = row / 63;
    ctx.globalAlpha = (dark ? .72 : .43) * (1 - t ** 1.3);
    for (let x = 0; x < w; x += 5) {
      const u = x / w;
      const wave = 90 * Math.cos(u * 6.28 + 2.95 + t * 2)
        + 49 * Math.sin(u * 14 + t * 4.2) + 24 * Math.cos(u * 20 + t * 4);
      const y = base - 35 + amplitude * wave + 218 * t;
      ctx.fillRect(x, y, 1.35, 1.35);
    }
  }
}
syncTheme();
window.addEventListener('load', () => {
  if (navigator.connection?.saveData) return;
  const alternate = new Image();
  alternate.fetchPriority = 'low';
  alternate.src = './images/report-' + (root.dataset.theme === 'dark' ? 'light' : 'dark') + '.png';
});
new ResizeObserver(drawWaves).observe(canvas);
