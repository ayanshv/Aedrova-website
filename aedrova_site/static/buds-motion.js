
(() => {
  const eyes = [
    [[257,206,26,52],[317,205,24,53]], [[245,199,29,59],[326,196,28,62]],
    [[217,202,28,56],[297,203,28,55]], [[252,167,24,48],[322,167,22,48]],
    [[230,202,26,54],[296,206,26,50]], [[211,217,24,48],[269,216,24,49]]
  ];
  const looks = ['builder','designer','marketing','finance','research','product'];
  const motion = matchMedia('(prefers-reduced-motion: reduce)');
  const atlas = new Image();
  const mounted = new Map();
  let timer;
  function mount() {
    document.querySelectorAll('.site-bud,.connected-bud').forEach((el) => {
      if (mounted.has(el) || el.closest('.home-story')) return;
      const index = looks.findIndex(look => el.classList.contains('look-' + look));
      if (index < 0) return;
      const canvas = document.createElement('canvas');
      canvas.width = canvas.height = 512;
      canvas.setAttribute('aria-hidden', 'true');
      canvas.style.cssText = 'width:100%;height:100%;display:block;pointer-events:none';
      const ctx = canvas.getContext('2d');
      if (!ctx) return;
      el.append(canvas);
      el.style.backgroundImage = 'none';
      const row = {el, canvas, ctx, index, offset: mounted.size * .71, closed: null};
      mounted.set(el, row);
      draw(row, false);
    });
  }
  function draw(row, closed) {
    if (row.closed === closed) return;
    const {ctx, index} = row;
    const sizeX = atlas.naturalWidth / 3, sizeY = atlas.naturalHeight / 2;
    const x0 = index % 3 * sizeX, y0 = Math.floor(index / 3) * sizeY;
    ctx.clearRect(0,0,512,512);
    ctx.drawImage(atlas,x0,y0,sizeX,sizeY,0,0,512,512);
    if (closed) eyes[index].forEach(([x,y,w,h], side) => {
      // Fill the eye with satin from its outer side, then draw a soft closed lid.
      const sx = side === 0 ? x - 9 : x + w + 5;
      ctx.drawImage(atlas, x0+sx*sizeX/512, y0+y*sizeY/512, 4*sizeX/512, h*sizeY/512, x,y,w,h);
      const line = y + h/2 - 2;
      ctx.beginPath();
      ctx.moveTo(x+3, line);
      ctx.quadraticCurveTo(x+w/2, line+11, x+w-3, line);
      ctx.strokeStyle = 'rgba(24,24,30,.92)';
      ctx.lineWidth = 4.2;
      ctx.lineCap = 'round';
      ctx.stroke();
    });
    row.closed = closed;
  }
  function schedule() {
    clearInterval(timer);
    mounted.forEach(row => draw(row,false));
    if (motion.matches || document.hidden) return;
    timer = setInterval(() => {
      const seconds = performance.now()/1000;
      mounted.forEach(row => {
        const rect = row.el.getBoundingClientRect();
        if (rect.bottom >= 0 && rect.top <= innerHeight) draw(row, (seconds+row.offset)%4.4 < .18);
      });
    }, 80);
  }
  atlas.onload = () => {
    mount(); schedule();
    new MutationObserver(() => { mount(); }).observe(document.body,{childList:true,subtree:true});
  };

  atlas.src = '/static/buds-atlas.png?v=20261209';
  document.addEventListener('visibilitychange', schedule);
  motion.addEventListener('change', schedule);
})();
