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
  prepareWaves();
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

const canvas = document.querySelector('canvas');
const ctx = canvas.getContext('2d');
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
const pointer = {x:0, y:0, targetX:0, targetY:0, active:false, strength:0};
let w, h, base, dark, stars;
let visible = false, frame = 0, previous = 0, time = 0;

function prepareWaves() {
  w = canvas.clientWidth;
  h = canvas.clientHeight;
  base = document.querySelector('.window').offsetTop;
  const scale = Math.min(devicePixelRatio, 2);
  canvas.width = w * scale;
  canvas.height = h * scale;
  ctx.scale(scale, scale);
  dark = root.dataset.theme === 'dark';
  const gradient = ctx.createLinearGradient(0, 0, w, 0);
  gradient.addColorStop(0, dark ? '#ff80ac' : '#df4d86');
  gradient.addColorStop(.48, '#cf89ee');
  gradient.addColorStop(1, dark ? '#9195ff' : '#6965da');
  ctx.fillStyle = gradient;
  let seed = 19;
  const random = () => (seed = seed * 16807 % 2147483647) / 2147483647;
  stars = Array.from({length:Math.ceil(w / 3)}, () => {
    const x = random() * w;
    const y = random() * base * 1.3;
    const size = random() ** 4 * 2 + .6;
    return {x, y, size, alpha:random() * Math.abs(x / w - .5) * 1.55};
  });
  drawWaves();
}

function drawWaves() {
  ctx.clearRect(0, 0, w, h);
  for (const star of stars) {
    ctx.globalAlpha = star.alpha;
    ctx.fillRect(star.x + 6 * Math.sin(time * .4 + star.y),
      star.y + 5 * Math.cos(time * .5 + star.x), star.size, star.size);
  }
  const amplitude = Math.min(1, w / 950);
  const radius = Math.min(165, w * .23);
  const drift = Math.sin(time * .36) * .19;
  const step = Math.max(5, w / 400);
  for (let row = 0; row < 56; row++) {
    const t = row / 55;
    ctx.globalAlpha = (dark ? .78 : .48) * (1 - t ** 1.3);
    ctx.beginPath();
    for (let x = 0; x < w; x += step) {
      const u = x / w;
      const wave = 90 * Math.cos(u * 6.28 + 2.95 + t * 2 + drift)
        + 42 * Math.sin(u * 14 + t * 4.2 - time * .45)
        + 20 * Math.cos(u * 20 + t * 4 - time * .72);
      const y = base - 35 + amplitude * wave + 218 * t;
      const dx = x - pointer.x, dy = y - pointer.y;
      const distance2 = dx * dx + dy * dy;
      if (pointer.strength > .001 && distance2 < radius * radius) {
        // Fade the displacement and its slope to zero at the ripple edge.
        const r = Math.sqrt(distance2) / radius;
        const falloff = pointer.strength * (1 - r * r) ** 2;
        const ripple = 12 * Math.sin(11 * r - time * 4);
        ctx.rect(x + falloff * dx * .45, y + falloff * (dy * .5 + ripple), 1.45, 1.45);
      } else {
        ctx.rect(x, y, 1.35, 1.35);
      }
    }
    ctx.fill();
  }
}

function animate(now) {
  frame = requestAnimationFrame(animate);
  if (now - previous < 32) return;
  const dt = Math.min((now - previous) / 1000, .06);
  previous = now;
  time += dt;
  const follow = 1 - Math.exp(-dt * 14);
  pointer.x += (pointer.targetX - pointer.x) * follow;
  pointer.y += (pointer.targetY - pointer.y) * follow;
  pointer.strength += (Number(pointer.active) - pointer.strength) * (1 - Math.exp(-dt * 6));
  drawWaves();
}

function updateMotion() {
  cancelAnimationFrame(frame);
  pointer.active = false;
  pointer.strength = 0;
  if (visible && !document.hidden && !dialog.open && !reducedMotion.matches) {
    previous = performance.now();
    frame = requestAnimationFrame(animate);
  } else if (reducedMotion.matches) {
    time = 0;
    drawWaves();
  }
}

const banner = canvas.closest('.hero');
banner.addEventListener('pointermove', event => {
  if (event.pointerType === 'touch' || reducedMotion.matches) return;
  const bounds = canvas.getBoundingClientRect();
  pointer.targetX = event.clientX - bounds.left;
  pointer.targetY = event.clientY - bounds.top;
  if (pointer.strength < .01) {
    pointer.x = pointer.targetX;
    pointer.y = pointer.targetY;
  }
  pointer.active = true;
});
function releasePointer() { pointer.active = false; }
banner.addEventListener('pointerleave', releasePointer);
window.addEventListener('blur', releasePointer);
window.addEventListener('scroll', releasePointer, {passive:true});
document.addEventListener('visibilitychange', updateMotion);
reducedMotion.addEventListener('change', updateMotion);
new MutationObserver(updateMotion).observe(dialog, {attributes:true, attributeFilter:['open']});
new IntersectionObserver(([entry]) => {
  visible = entry.isIntersecting;
  updateMotion();
}).observe(canvas);
syncTheme();
window.addEventListener('load', () => {
  if (navigator.connection?.saveData) return;
  const alternate = new Image();
  alternate.fetchPriority = 'low';
  alternate.src = './images/report-' + (root.dataset.theme === 'dark' ? 'light' : 'dark') + '.png';
});
new ResizeObserver(prepareWaves).observe(banner);
