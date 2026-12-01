'use strict';
const $ = (selector) => document.querySelector(selector);

const memory = new Map();
let preferenceChoice = null;
try{preferenceChoice=JSON.parse(localStorage.getItem('aedrova-storage-choice'));}catch{}
function preferencesAllowed(){try{return JSON.parse(localStorage.getItem('aedrova-storage-choice'))==='preferences';}catch{return false;}}
const storage = {
  get(key,fallback=null){
    if(memory.has(key))return memory.get(key);
    if(preferencesAllowed())try{return JSON.parse(localStorage.getItem(key))??fallback;}catch{}
    return fallback;
  },
  set(key,value){memory.set(key,value);if(preferencesAllowed())try{localStorage.setItem(key,JSON.stringify(value));}catch{}}
};
const storageNotice=document.querySelector('#storage-notice');
function showStorageChoices(){if(storageNotice)storageNotice.hidden=false;}
document.querySelectorAll('[data-storage-settings]').forEach(button=>button.addEventListener('click',()=>{showStorageChoices();storageNotice?.querySelector('button')?.focus();}));
if(storageNotice){
  storageNotice.hidden=['preferences','essential'].includes(preferenceChoice);
  storageNotice.querySelectorAll('[data-storage-choice]').forEach(button=>button.addEventListener('click',()=>{
    preferenceChoice=button.dataset.storageChoice;
    try{
      localStorage.setItem('aedrova-storage-choice',JSON.stringify(preferenceChoice));
      const keys=['aedrova-theme','aedrova-intro','aedrova-plan','aedrova-intro-complete','aedrova-language'];
      if(preferenceChoice==='essential')keys.forEach(key=>localStorage.removeItem(key));
      else memory.forEach((value,key)=>localStorage.setItem(key,JSON.stringify(value)));
    }catch{}
    storageNotice.hidden=true;
  }));
}
const savedTheme = storage.get('aedrova-theme');
const theme = savedTheme === 'dark' ? 'dark' : 'light';
document.documentElement.dataset.theme=theme;
function paintBrowserBar(){const bar=document.querySelector('meta[name="theme-color"]');if(bar)bar.content=getComputedStyle(document.documentElement).getPropertyValue('--bg').trim()||bar.content;}
paintBrowserBar();
document.querySelectorAll('.theme-toggle').forEach(button=>button.addEventListener('click',()=>{const next=document.documentElement.dataset.theme==='dark'?'light':'dark';document.documentElement.dataset.theme=next;storage.set('aedrova-theme',next);paintBrowserBar();}));
document.querySelectorAll('.desktop-nav a,.mobile-menu a').forEach(link=>{if(link.getAttribute('href')===location.pathname&&location.pathname!=='/')link.setAttribute('aria-current','page');});


const film=$('.hero-film');
if(film){
  const nav=$('.nav'),video=film.querySelector('.film-video'),toggle=film.querySelector('.film-toggle');
  const reduced=matchMedia('(prefers-reduced-motion: reduce)');
  let visible=true,paused=reduced.matches,blocked=false,pending=false,upstaged=false;
  video.muted=true;video.defaultMuted=true;
  function renderFilm(){
    const stopped=paused||blocked;
    toggle.textContent=stopped?'Play motion':'Pause motion';
    toggle.setAttribute('aria-label',stopped?'Play background motion':'Pause background motion');
  }
  // The tools in the headline trade places one at a time, and hold whenever the film is paused or unseen.
  const slots=[...film.querySelectorAll('.tool-slot')],tools=(film.querySelector('h1').dataset.tools||'').split(',');
  const settle='cubic-bezier(0.23, 1, 0.32, 1)',soft={opacity:0,filter:'blur(8px)',transform:'scale(0.8)'},sharp={opacity:1,filter:'blur(0)',transform:'scale(1)'};
  let turn=0,upcoming=slots.length,timer=0;
  // The first three get a moment to be read before anything changes.
  function tick(){swapTool();timer=setTimeout(tick,1400);}
  const nameOf=image=>image.getAttribute('src').split('/').pop().replace('.svg','');
  function swapTool(){
    const slot=slots[turn++%slots.length],shown=slots.map(item=>nameOf(item.lastElementChild));
    while(shown.includes(tools[upcoming%tools.length]))upcoming++;
    const image=new Image(80,80);image.alt='';image.src='/static/tools/'+tools[upcoming++%tools.length]+'.svg';
    image.decode().then(()=>{
      const old=slot.lastElementChild;slot.append(image);
      image.animate([soft,sharp],{duration:420,delay:110,easing:settle,fill:'backwards'});
      old.animate([sharp,soft],{duration:220,easing:settle,fill:'forwards'}).finished.then(()=>old.remove());
    }).catch(()=>{});
  }
  function syncTools(){
    const run=slots.length>0&&!paused&&visible&&!upstaged&&!document.hidden;
    if(run&&!timer)timer=setTimeout(tick,turn?1400:2600);
    if(!run&&timer){clearTimeout(timer);timer=0;}
  }
  function syncFilm(){
    syncTools();
    if(!paused&&visible&&!upstaged&&!document.hidden){
      if(!video.hasAttribute('src')){video.src=video.dataset.src;video.load();}
      if(!pending){
        pending=true;
        video.play().catch(error=>{
          if(error.name!=='AbortError'&&!paused&&visible&&!document.hidden){blocked=true;renderFilm();}
        }).finally(()=>{pending=false;});
      }
    }else video.pause();
    renderFilm();
  }
  video.addEventListener('playing',()=>{blocked=false;video.classList.add('active');renderFilm();});
  video.addEventListener('error',()=>{video.classList.remove('active');blocked=true;renderFilm();});
  toggle.addEventListener('click',()=>{
    paused=blocked?false:!paused;blocked=false;
    if(video.error){video.src=video.dataset.src;video.load();}
    syncFilm();
  });
  document.addEventListener('visibilitychange',syncFilm);
  // Only one thing moves at a time: the film holds while the demo has the screen.
  document.addEventListener('aedrova:demo',event=>{upstaged=event.detail;syncFilm();});
  reduced.addEventListener('change',event=>{paused=event.matches;syncFilm();});
  if('IntersectionObserver' in window){
    new IntersectionObserver(entries=>{visible=entries[0].isIntersecting;syncFilm();},{threshold:.05}).observe(film);
    // Clear only while nothing but film is behind it: solid before the headline slides under.
    new IntersectionObserver(entries=>{const last=entries[entries.length-1];nav.classList.toggle('nav-over-film',last.boundingClientRect.top>64);},{rootMargin:'-64px 0px 100000px 0px',threshold:1}).observe(film.querySelector('h1'));
  }else nav.classList.remove('nav-over-film');
  syncFilm();
}
const demo=$('.demo-video');
if(demo){
  const toggle=$('.demo-toggle'),root=document.documentElement;
  const wide=matchMedia('(min-width: 701px)'),reduced=matchMedia('(prefers-reduced-motion: reduce)');
  let inView=false,wanted=!reduced.matches,loaded='';
  const cut=()=>(wide.matches?'wide':'tall')+'-'+(root.dataset.theme==='dark'?'dark':'light');
  function label(){
    toggle.textContent=wanted?'Pause demo':'Play demo';
    toggle.setAttribute('aria-label',wanted?'Pause product demo':'Play product demo');
  }
  function syncDemo(){
    const name=cut();
    const stamp='?v='+demo.dataset.version;
    demo.poster='/static/demo/'+name+'.webp'+stamp;
    demo.width=wide.matches?1920:1080;demo.height=wide.matches?1200:1350;
    if(loaded&&loaded!==name){demo.removeAttribute('src');demo.load();loaded='';}
    const play=wanted&&inView&&!document.hidden;
    if(play&&!loaded){loaded=name;demo.src='/static/demo/'+name+'.mp4'+stamp;}
    if(play)demo.play().catch(error=>{if(error.name!=='AbortError'){wanted=false;label();}});
    else demo.pause();
    label();
    document.dispatchEvent(new CustomEvent('aedrova:demo',{detail:inView}));
  }
  toggle.addEventListener('click',()=>{wanted=!wanted;if(wanted)inView=true;syncDemo();});
  new MutationObserver(syncDemo).observe(root,{attributes:true,attributeFilter:['data-theme']});
  wide.addEventListener('change',syncDemo);
  reduced.addEventListener('change',event=>{wanted=!event.matches;syncDemo();});
  document.addEventListener('visibilitychange',syncDemo);
  // It starts once you scroll it up the screen, not while it only peeks over the film.
  if('IntersectionObserver' in window)new IntersectionObserver(entries=>{inView=entries[entries.length-1].intersectionRatio>=.5;syncDemo();},{rootMargin:'0px 0px -25% 0px',threshold:[0,.5]}).observe(demo);
  else{inView=true;}
  syncDemo();
}
const menuButton=$('.menu-toggle'),menu=$('#mobile-menu');
if(menuButton&&menu){
  const behind=[$('main'),$('footer'),$('.nav .wordmark')];
  function setMenu(open){
    menu.hidden=!open;menuButton.setAttribute('aria-expanded',String(open));menuButton.setAttribute('aria-label',open?'Close navigation':'Open navigation');document.body.classList.toggle('menu-open',open);
    behind.forEach(element=>{if(element)element.inert=open;});
    if(open)menu.querySelector('a').focus();else menuButton.focus();
  }
  menuButton.addEventListener('click',()=>setMenu(menu.hidden));
  menu.querySelectorAll('a').forEach(link=>link.addEventListener('click',()=>setMenu(false)));
  document.addEventListener('keydown',event=>{
    if(menu.hidden)return;
    if(event.key==='Escape'){event.preventDefault();setMenu(false);}
    if(event.key==='Tab'){
      const controls=[menuButton,...menu.querySelectorAll('a,button')];const first=controls[0],last=controls[controls.length-1];
      if(event.shiftKey&&document.activeElement===first){event.preventDefault();last.focus();}
      else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first.focus();}
    }
  });
  matchMedia('(min-width: 1081px)').addEventListener('change',event=>{if(event.matches&&!menu.hidden)setMenu(false);});
}

if(!matchMedia('(prefers-reduced-motion: reduce)').matches && 'IntersectionObserver' in window){document.documentElement.classList.add('js-motion');const observer=new IntersectionObserver(entries=>entries.forEach(entry=>{if(entry.isIntersecting){entry.target.classList.add('visible');observer.unobserve(entry.target);}}),{threshold:.08});document.querySelectorAll('.reveal, .team-member').forEach(element=>observer.observe(element));}
let toastTimer;function notice(message){const toast=$('.toast');toast.textContent=message;toast.classList.add('visible');clearTimeout(toastTimer);toastTimer=setTimeout(()=>toast.classList.remove('visible'),6500);}
let csrf='';async function api(path,body,signal){const response=await fetch(path,{signal,credentials:'same-origin',method:body===undefined?'GET':'POST',headers:body===undefined?{}:{'Content-Type':'application/json','X-CSRF-Token':csrf},body:body===undefined?undefined:JSON.stringify(body)});let data;try{data=await response.json();}catch{throw new Error('The service did not respond. Please try again.');}if(!response.ok)throw new Error(data.error||data.detail||'Could not complete this request. Please retry.');return data;}
async function busy(button,operation){const children=[...button.childNodes];button.disabled=true;button.setAttribute('aria-busy','true');button.textContent='One moment…';try{await operation();}catch(error){notice(error.message);}finally{button.disabled=false;button.removeAttribute('aria-busy');button.replaceChildren(...children);}}
const params=new URLSearchParams(location.search);if(['pro_monthly','pro_annual','power_monthly','power_annual'].includes(params.get('plan')))storage.set('aedrova-plan',params.get('plan'));
if(params.has('cancelled'))notice('Checkout cancelled. No new subscription was confirmed.');if(params.has('login_error'))notice('Google sign-in did not finish. Please try again.');
const form=$('#onboarding-form');
if(form){
  const saved=storage.get('aedrova-intro',{});
  const state=saved&&typeof saved==='object'&&!Array.isArray(saved)?saved:{};

  let step=0;
  const fields=[...form.querySelectorAll('fieldset')];
  const lastStep=fields.length-1;
  const nickname=$('#nickname'),firstWin=$('#first-win'),referralDetail=$('#referral-detail');
  nickname.value=state.nickname||'Aedrova';
  firstWin.value=state.first_win||'';
  referralDetail.value=state.referral==='prefer_not'?'':state.referral_detail||'';
  referralDetail.disabled=state.referral==='prefer_not';
  function save(){
    delete state.step;
    state.nickname=nickname.value;
    state.first_win=firstWin.value;
    state.referral_detail=referralDetail.value;
    storage.set('aedrova-intro',state);
  }
  function show(advance=false){
    fields.forEach((field,index)=>field.hidden=index!==step);
    document.querySelectorAll('.wizard-progress span').forEach((span,index)=>span.classList.toggle('done',index<=step));
    $('.wizard-progress').setAttribute('aria-label',`Question ${step+1} of ${fields.length}`);
    $('#wizard-back').hidden=step===0;
    $('#wizard-next').innerHTML=step===lastStep?'See my plans <span>↗</span>':'Continue <span>→</span>';
    const heading=fields[step].querySelector('h2');
    heading.tabIndex=-1;heading.focus({preventScroll:true});
    if(advance)fields[step].scrollIntoView({behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth',block:'start'});
    save();
  }
  form.querySelectorAll('.option-grid').forEach(group=>{
    const response=group.closest('fieldset').querySelector('.intro-response');
    group.querySelectorAll('button').forEach(button=>{
      const selected=state[group.dataset.answer]===(button.dataset.value||button.textContent);
      button.setAttribute('aria-pressed',String(selected));
      if(selected&&response)response.textContent=button.dataset.response||'';
      button.addEventListener('click',()=>{
        state[group.dataset.answer]=button.dataset.value||button.textContent;
        if(group.dataset.answer==='referral'){referralDetail.disabled=state.referral==='prefer_not';if(referralDetail.disabled)referralDetail.value='';}
        group.querySelectorAll('button').forEach(item=>item.setAttribute('aria-pressed',String(item===button)));
        if(response)response.textContent=button.dataset.response||'';
        save();
      });
    });
  });
  nickname.addEventListener('input',save);firstWin.addEventListener('input',save);referralDetail.addEventListener('input',save);
  $('#wizard-back').addEventListener('click',()=>{if(step>0){step--;show(true);}});
  function seePlans(){save();if(window.AedrovaPreparation)window.AedrovaPreparation.plans();else location.href='/plans';}
  $('#wizard-next').addEventListener('click',()=>{if(step===lastStep)seePlans();else{step++;show(true);}});
  $('#wizard-skip').addEventListener('click',event=>{if(event.ctrlKey||event.metaKey||event.shiftKey||event.altKey)return;event.preventDefault();seePlans();});
  form.addEventListener('submit',event=>{event.preventDefault();$('#wizard-next').click();});
  show();
}
const inquiry=$('#enterprise-form');if(inquiry)inquiry.addEventListener('submit',event=>{event.preventDefault();busy(inquiry.querySelector('button[type=submit]'),async()=>{const body=Object.fromEntries(new FormData(inquiry));await api('/api/inquiries',body);inquiry.hidden=true;$('#inquiry-success').hidden=false;$('#inquiry-success').tabIndex=-1;$('#inquiry-success').focus();});});
if ($('#workspace') && $('#billing-plan')) {
  let selected = '', spaces = [], checkoutReady = false, testMode = false, earlyAccessActive = false;
  let balanceRevision = 0, personalBilling = false;
  const select = $('#workspace'), status = $('#account-status'), planSelect = $('#billing-plan');
  let plan = storage.get('aedrova-plan', 'pro_monthly');
  if (![...planSelect.options].some(option => option.value === plan)) plan = 'pro_monthly';
  planSelect.value = plan;
  function renderPlan() {
    plan = planSelect.value;
    storage.set('aedrova-plan', plan);
    const address = new URL(location.href); address.searchParams.set('plan', plan);
    history.replaceState(null, '', address.href);
    $('#selected-plan').textContent = planSelect.selectedOptions[0].dataset.description +
      ', renews until cancelled.';
    $('#order-billing').textContent = planSelect.selectedOptions[0].dataset.interval === 'year' ? 'Annual' : 'Monthly';
    $('#order-price').textContent = planSelect.selectedOptions[0].dataset.description;
    $('#confirm-team-checkout').checked = false;
    $('#checkout').disabled = true;
  }
  $('#activate-free').addEventListener('click', () => busy($('#activate-free'), async () => { await api('/api/free/' + encodeURIComponent(select.value), {}); await balance(); }));
  renderPlan();
  planSelect.addEventListener('change', renderPlan);
  function checkoutKey(kind = plan) {
    const scope = personalBilling && kind !== 'ai_credits' ? 'account' : selected;
    const key = 'aedrova-checkout-' + scope + '-' + kind;
    let value = storage.get(key);
    if (!value || value.expires < Date.now()) {
      value = {id: crypto.randomUUID(), expires: Date.now() + 29 * 60 * 1000};
      storage.set(key, value);
    }
    return value.id;
  }
  async function accountBilling() {
    const message = $('#personal-billing-status');
    const data = await api('/api/billing/account');
    const active = data.status === 'active' && data.period_end * 1000 > Date.now();
    message.textContent = active
      ? 'Your ' + ({monthly:'Pro', annual:'Teams'}[data.plan] || 'paid') + ' subscription is active.'
      : 'Subscribe with your own Aedrova account.';
    message.hidden = false;
    $('#order-workspace').textContent = '';
    $('#checkout').dataset.available = String(checkoutReady && !active);
    $('#checkout').hidden = earlyAccessActive;
    $('#portal').hidden = !data.has_billing || data.status === 'pending';
    $('#portal').disabled = $('#portal').hidden;
  }
  async function balance() {
    const revision = ++balanceRevision;
    selected = select.value;
    storage.set('aedrova-workspace', selected);
    const address = new URL(location.href);
    if (selected) address.searchParams.set('workspace', selected);
    else address.searchParams.delete('workspace');
    history.replaceState(null, '', address.href);
    if (!personalBilling) {
      $('#checkout').disabled = true;
      $('#portal').disabled = true;
    }
    $('#topup').disabled = true;
    $('#balance').hidden = true;
    if (!selected) {
      status.textContent = 'Create your first workspace to continue. Signing in never charges your card.';
      return;
    }
    const entry = spaces.find(space => space.id === selected);
    let canManage = ['owner', 'admin'].includes(entry?.billing_role || entry?.role);
    const child = !!entry?.parent_id;
    $('#move-subspace-panel').hidden = !child || entry?.billing_role !== 'owner' || entry?.role !== 'owner';
    $('#confirm-space-move').checked = false;
    if (!personalBilling) {
      $('#billing-controls').hidden = !canManage || child || earlyAccessActive;
      $('#checkout').hidden = !canManage || child || earlyAccessActive;
      $('#portal').hidden = !canManage;
      $('#order-workspace').textContent = entry?.name || 'Your workspace';
      $('#confirm-team-checkout').checked = false;
    }
    $('#activate-free').hidden = !canManage || child;
    status.textContent = 'Checking this workspace…';
    const data = await api('/api/balance/' + encodeURIComponent(selected));
    if (revision !== balanceRevision) return;
    $('#balance').replaceChildren();
    if (!personalBilling) {
      $('#portal').disabled = !canManage || !data.has_billing || ['no_plan', 'pending'].includes(data.status);
      $('#checkout').disabled = true;
      $('#checkout').dataset.available = String(canManage && !child && checkoutReady && !(data.status === 'active' && data.plan !== 'free'));
    }
    $('#topup').hidden = data.personal || !canManage || child || $('#topup').dataset.enabled !== 'true';
    $('#activate-free').disabled = $('#activate-free').dataset.enabled !== 'true' || !canManage || data.status === 'active';
    if (data.status === 'active') {
      const monthlyBudget = Math.max(1, data.monthly_budget || data.allowance);
      for (const [label, value] of [['Monthly AI available', Math.min(100, Math.max(0, Math.round(100 * (monthlyBudget - (data.monthly_spent || 0)) / monthlyBudget)))], ['Monthly AI used', Math.min(100, Math.round(100 * (data.monthly_spent || 0) / monthlyBudget))]]) {
        const div = document.createElement('div'), small = document.createElement('small'), strong = document.createElement('strong');
        small.textContent = label; strong.textContent = value + '%';
        div.append(small, strong); $('#balance').append(div);
      }
      const reset = document.createElement('p');
      reset.textContent = 'Monthly reset: ' + new Date((data.reset_at || data.period_end) * 1000).toLocaleDateString() + ' · ' + (data.monthly_requests || 0) + '/' + (data.monthly_request_limit || 0) + ' model requests';
      $('#balance').append(reset);
      if (data.five_hour_budget) { const rolling = document.createElement('p'); rolling.textContent = 'Five-hour AI capacity: ' + Math.max(0, Math.round(100 * (1 - data.five_hour_spent / data.five_hour_budget))) + '% available.'; $('#balance').append(rolling); }
      if (data.usage_alerts?.length && canManage) { const alert = document.createElement('p'); alert.textContent = 'AI usage has reached ' + Math.max(...data.usage_alerts) + '% of its monthly AI capacity.'; $('#balance').append(alert); }
      $('#balance').hidden = false;
      $('#topup').disabled = !canManage || data.plan === 'free';
      status.textContent = data.early_access ? 'Your team has limited early access until ' + new Date(data.early_access_ends_at * 1000).toLocaleString() + '. No payment or subscription was created. Plan usage limits apply.' : testMode ? 'Test subscription confirmed. Paid AI remains disabled in this sandbox.' :
        (data.personal ? 'Your ' : 'This workspace’s ') + ({free:'Free',monthly:'Pro',annual:'Teams',pro_monthly:'Pro',pro_annual:'Pro',power_monthly:'Teams',power_annual:'Teams'}[data.plan] || data.plan) + ' plan is active. ' + (child && !data.personal ? 'Shared with ' + (data.billing_name || 'your parent Space') + '. ' : '') + (data.available <= (data.monthly_budget || data.allowance) * 0.1 ? 'Your AI allowance is nearly used. Review your plan or wait for the monthly reset. Human chat stays available.' : 'Run your builds from the desktop app.');
    } else {
      status.textContent = !canManage ? 'This workspace has no AI plan available to you.' :
        checkoutReady ? 'Review your selected plan on Stripe before confirming. ' + (testMode ? 'Test payments only.' : '') :
        'Paid beta checkout is being prepared. No payment has been taken. Your workspace is ready for the desktop app.';
    }
  }
  async function load(preferredWorkspace = '') {
    const session = await api('/api/session');
    earlyAccessActive=!!session.early_access_active;
    csrf = session.csrf; checkoutReady = session.checkout_enabled && !earlyAccessActive; testMode = session.stripe_test_mode;
    personalBilling = !!session.personal_billing_enabled;
    if (personalBilling) await accountBilling();
    if(session.early_access_active)$('#activate-free').textContent='Start free early access · no card';
    $('#topup').dataset.enabled = String(session.topup_enabled);
    $('#topup').hidden = !session.topup_enabled;
    $('#subspace-creation').hidden = !session.space_hierarchy_enabled;
    spaces = await api('/api/workspaces'); select.replaceChildren();
    if (!spaces.length) {
      const option = document.createElement('option'); option.value = ''; option.textContent = 'Your first workspace'; select.append(option);
    }
    $('#subspace-parent').replaceChildren();
    $('#move-parent').replaceChildren();
    for (const space of spaces) {
      const option = document.createElement('option'); option.value = space.id; option.textContent = (space.parent_id ? '↳ ' : '') + space.name + ' · ' + space.role; select.append(option);
      if (['owner','admin'].includes(space.billing_role || space.role) && ['owner','admin'].includes(space.role)) { const parent = document.createElement('option'); parent.value = space.id; parent.textContent = space.name; $('#subspace-parent').append(parent); const destination = parent.cloneNode(true); $('#move-parent').append(destination); }
    }
    const saved = preferredWorkspace || new URL(location.href).searchParams.get('workspace') || storage.get('aedrova-workspace');
    if (spaces.some(space => space.id === saved)) select.value = saved;
    await balance();
  }
  select.addEventListener('change', () => balance().catch(error => { status.textContent = error.message; }));
  $('#create-workspace').addEventListener('click', event => busy(event.currentTarget, async () => {
    const name = $('#new-workspace').value.trim();
    if (!name) throw new Error('Give your workspace a name first.');
    const intro = storage.get('aedrova-intro', {});
    const nickname = /^[A-Za-z0-9][A-Za-z0-9 _-]{0,31}$/.test((intro.nickname || '').trim()) ? intro.nickname.trim() : 'Aedrova';
    const result = await api('/api/workspaces', {name, nickname});
    storage.set('aedrova-workspace', result.id); $('#new-workspace').value = '';
    await load(result.id); notice('Your team’s workspace is ready.');
  }));
  $('#move-subspace').addEventListener('click', event => busy(event.currentTarget, async () => {
    const entry = spaces.find(space => space.id === selected);
    if (!$('#confirm-space-move').checked) throw new Error('Confirm the shared billing change before moving.');
    const result = await api('/api/subspaces/' + encodeURIComponent(selected) + '/move', {parent_id:$('#move-parent').value,expected_parent:entry.parent_id,confirmed:true}); await load(result.id); notice('Subspace moved. New work uses the destination’s shared capacity.');
  }));
  $('#confirm-team-checkout').addEventListener('change', event => { $('#checkout').disabled = !event.target.checked || $('#checkout').dataset.available !== 'true'; });
  $('#create-subspace').addEventListener('click', event => busy(event.currentTarget, async () => {
    const name = $('#new-workspace').value.trim(), parent_id = $('#subspace-parent').value;
    if (!name || !parent_id) throw new Error('Choose a parent Space and name your subspace.');
    const result = await api('/api/workspaces', {name, parent_id}); await load(result.id); notice('Subspace ready. Your parent’s subscription is shared.');
  }));
  function redirectStripe(value, hostname) {
    const target = new URL(value);
    if (target.protocol !== 'https:' || target.hostname !== hostname || target.username || target.password)
      throw new Error('Billing returned an unexpected address.');
    return target.href;
  }
  $('#checkout').addEventListener('click', event => busy(event.currentTarget, async () => {
    if (!$('#confirm-team-checkout').checked) throw new Error('Review and confirm your order summary first.');
    const prepare = async signal => {
      const body = {plan, request_id: checkoutKey()};
      if (!personalBilling) body.workspace = selected;
      const result = await api('/api/checkout', body, signal);
      return redirectStripe(result.url, 'checkout.stripe.com');
    };
    if (window.AedrovaPreparation) await window.AedrovaPreparation.checkout(prepare);
    else location.href = await prepare();
  }));
  $('#portal').addEventListener('click', event => busy(event.currentTarget, async () => {
    const path = personalBilling ? '/api/billing/account/portal' : '/api/portal/' + encodeURIComponent(selected);
    const result = await api(path, {}); location.href = redirectStripe(result.url, 'billing.stripe.com');
  }));
  $('#topup').addEventListener('click', event => busy(event.currentTarget, async () => {
    const result = await api('/api/topup', {workspace: selected, plan: 'ai_credits', request_id: checkoutKey('ai_credits')});
    location.href = redirectStripe(result.url, 'checkout.stripe.com');
  }));
  $('#logout').addEventListener('click', event => busy(event.currentTarget, async () => { await api('/api/logout', {}); location.href = '/account'; }));
  load().catch(error => {
    if (select.options.length === 1 && select.options[0].textContent === 'Loading your spaces…') select.options[0].textContent = 'Workspace unavailable';
    status.textContent = error.message; $('#checkout').disabled = true; $('#portal').disabled = true;
  });
}
if ($('[data-checkout-return]')) {
  let attempts = 0;
  const status = $('#payment-status'), button = $('#check-payment');
  async function checkPayment() {
    const reference = params.get('session_id');
    if (!reference) { status.textContent = 'Sign in to your account to view subscription status.'; button.hidden = true; return; }
    const data = await api('/api/checkout/status?session_id=' + encodeURIComponent(reference));
    if (data.workspace) {
      storage.set('aedrova-workspace', data.workspace);
      $('#payment-account').href = '/account?workspace=' + encodeURIComponent(data.workspace);
    }
    if (data.billing_status === 'active') {
      status.textContent = data.stripe_test_mode ? 'Test subscription confirmed. Paid AI remains disabled in this sandbox.' : 'Your subscription is confirmed.';
      button.hidden = true;
    } else if (data.checkout_status === 'expired') {
      status.textContent = 'This checkout expired. Return to your account to start again.';
    } else {
      status.textContent = data.payment_status === 'paid' ? 'Payment received. Waiting for secure subscription confirmation…' : 'Payment is not confirmed yet. Return to your account or check again.';
      if (++attempts < 6) setTimeout(() => checkPayment().catch(error => { status.textContent = error.message; }), 3000);
    }
  }
  button.addEventListener('click', event => busy(event.currentTarget, checkPayment));
  checkPayment().catch(() => { status.textContent = 'Sign in to your account to check this payment. Paid access is never enabled by this return page alone.'; });
}

const waitlistForm=$('#waitlist-form');
if(waitlistForm){
  waitlistForm.addEventListener('submit',async event=>{
    event.preventDefault();
    if(!waitlistForm.reportValidity())return;
    const submit=waitlistForm.querySelector('button[type=submit]'),error=$('#waitlist-error');
    if(submit.disabled)return;
    error.hidden=true;submit.disabled=true;submit.setAttribute('aria-busy','true');
    try{
      const fields=new FormData(waitlistForm);
      const intro=storage.get('aedrova-intro',{});
      const source=['chatgpt','claude','gemini','perplexity','search','social','friend','other','prefer_not'].includes(intro?.referral)?intro.referral:'';
      await api('/api/waitlist',{email:String(fields.get('email')).trim(),consent:fields.get('consent')==='on',age_confirmed:fields.get('age_confirmed')==='on',referral_source:source,referral_detail:source&&source!=='prefer_not'?String(intro.referral_detail||'').slice(0,160):''});
      $('#waitlist-entry').hidden=true;$('#waitlist-success').hidden=false;$('#waitlist-success').focus();
      waitlistForm.reset();
    }catch(problem){error.textContent=problem.message;error.hidden=false;}
    finally{submit.disabled=false;submit.removeAttribute('aria-busy');}
  });
}

const unsubscribeForm=$('#unsubscribe-form');
if(unsubscribeForm)unsubscribeForm.addEventListener('submit',async event=>{
  event.preventDefault();const button=unsubscribeForm.querySelector('button');
  if(button.disabled)return;button.disabled=true;
  const result=$('#unsubscribe-result');
  try{await api('/api/unsubscribe',{token:params.get('token')||''});result.textContent='You’re unsubscribed from launch updates. Required account notices are unchanged.';button.hidden=true;}
  catch(error){result.textContent=error.message;button.disabled=false;}
});


const pricing=document.querySelector('[data-pricing]');
if(pricing){document.querySelectorAll('[data-billing-choice]').forEach(choice=>choice.addEventListener('click',event=>{
  if(event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;
  event.preventDefault();
  pricing.querySelectorAll('[data-price-interval]').forEach(price=>{price.hidden=price.dataset.priceInterval!==choice.dataset.billingChoice;});
  pricing.querySelectorAll('[data-subscription-tier]').forEach(link=>{link.href='/account?plan='+link.dataset.subscriptionTier+'_'+choice.dataset.billingChoice;});
  document.querySelectorAll('[data-billing-choice]').forEach(link=>link.setAttribute('aria-current',String(link===choice)));
  history.replaceState(null,'',choice.href);
}));}



const earlyOffer=document.querySelector('[data-early-access]');
if(earlyOffer&&!earlyOffer.hidden){
  let initialRemaining=Number(earlyOffer.dataset.remaining);
  let receivedAt=performance.now();
  let offerInterval,offerSync;
  function updateOffer(){
    const remaining=Math.max(0,Math.floor(initialRemaining-(performance.now()-receivedAt)/1000));
    const days=Math.floor(remaining/86400),hours=Math.floor(remaining%86400/3600),minutes=Math.floor(remaining%3600/60),seconds=remaining%60;
    earlyOffer.querySelector('[data-offer-countdown]').textContent=`${days}d ${String(hours).padStart(2,'0')}h ${String(minutes).padStart(2,'0')}m ${String(seconds).padStart(2,'0')}s`;
    if(remaining===0){
      clearInterval(offerInterval);
      clearInterval(offerSync);
      earlyOffer.hidden=true;
      pricing?.classList.remove('early-access-active');
      document.querySelectorAll('[data-offer-price],[data-offer-note]').forEach(el=>{el.hidden=true;});
      document.querySelectorAll('[data-regular-note]').forEach(el=>{el.hidden=false;});
    }
  }
  async function syncOffer(){
    if(earlyOffer.hidden||document.hidden)return;
    try{
      const response=await fetch('/api/early-access',{cache:'no-store',credentials:'omit'});
      if(!response.ok)return;
      const current=await response.json();
      if(current.ends_at!==Number(earlyOffer.dataset.endsAt)||!Number.isFinite(current.remaining_seconds))return;
      initialRemaining=Math.max(0,current.remaining_seconds);receivedAt=performance.now();updateOffer();
    }catch{                                                                  }
  }
  updateOffer();
  if(initialRemaining>0){offerInterval=setInterval(updateOffer,1000);offerSync=setInterval(syncOffer,60000);}
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)syncOffer();});
}
