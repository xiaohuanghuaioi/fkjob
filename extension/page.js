(() => {
 const adapterVersion='0.33';
 if(window.FKJOBPage?.version===adapterVersion)return;
 let sideEffect=false,sendAttempted=false;
 let searchProgress=null;
 let searchPositionRestored=false;
 let searchPositionKey='';
 let searchStaleLoads=0;
 const limitNotices=new WeakMap();
 const quotaNotices=new WeakMap();
 const accountId=()=>{const value=window._PAGE?.uid;return value&&/^[a-zA-Z0-9_-]{1,128}$/.test(String(value))?String(value):'';};
 const sleep=ms=>new Promise(r=>setTimeout(r,ms)),text=e=>(e?.innerText||e?.textContent||'').replace(/\s+/g,' ').trim();
 const visible=e=>!!e&&e.getBoundingClientRect().width>0&&e.getBoundingClientRect().height>0&&getComputedStyle(e).visibility!=='hidden';
 const pick=(root,selectors)=>{for(const s of selectors){const el=root.querySelector(s);if(el&&text(el))return text(el);}return'';};
 function paragraph(e){let value=e?.innerText||e?.textContent||'';if(e?.querySelector('br')&&!value.includes('\n')){const clone=e.cloneNode(true);clone.querySelectorAll('br').forEach(br=>br.replaceWith('\n'));value=clone.textContent||'';}return value.replace(/\r\n?/g,'\n').replace(/\u00a0/g,' ').split('\n').map(line=>line.replace(/[ \t]+/g,' ').trim()).join('\n').replace(/\n{3,}/g,'\n\n').trim();}
 const pickParagraph=(root,selectors)=>{for(const s of selectors){const el=root.querySelector(s);if(el&&paragraph(el))return paragraph(el);}return'';};
 function verificationRequired(){
  const body=text(document.body).slice(0,3500);
  const rateNotice=[...document.querySelectorAll('[role="alert"],[role="dialog"],.toast,.toast-message,.dialog-wrap,.error-content,.error-page')].some(e=>visible(e)&&!e.closest('.job-sec-text,.im-list,.chat-conversation')&&/(?:操作|请求|访问)(?:过于|太)?频繁|请降低访问频率/.test(text(e)));
  return rateNotice||/请完成安全验证|拖动滑块|点击进行验证|访问过于频繁|账号异常/.test(body)||[...document.querySelectorAll('.captcha-container,.verify-container,[class*="captcha-panel"]')].some(visible);
 }
 function accessRestriction(){
  const notices=[...document.querySelectorAll('[role="dialog"],[role="alert"],.dialog-wrap,.dialog-container,.ui-dialog,.error-content,.error-page,.access-denied,.security-tip')].filter(visible);
  // Error documents have no job/chat content. Never treat quoted JD or chat
  // text as a platform restriction, nor retain the IP shown on the error page.
  if(!document.querySelector('.job-sec-text,.job-card-wrapper,.job-card-box,.chat-conversation,.im-list'))notices.push(document.body);
  for(const notice of notices){
   if(notice?.closest('.job-sec-text,.im-list,.message-list,.chat-conversation,[contenteditable],textarea'))continue;
   const value=text(notice);
   if(!/(?:账[户号].{0,12}异常行为|访问受限|暂时无法访问此页面)/.test(value)||!/(?:限制访问|恢复正常|请勿频繁提交刷新请求)/.test(value))continue;
   const date=value.match(/将于\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}(?::\d{2})?)\s*恢复正常/);
   return{code:'BOSS_ACCESS_RESTRICTED',message:'BOSS 提示账户存在异常行为，已暂时限制访问'+(date?`，将于 ${date[1]} ${date[2]} 恢复正常`:''),...(date?{resumeAfter:`${date[1]}T${date[2]}${date[2].length===5?':00':''}+08:00`}:{})};
  }
  return null;
 }
 function communicationQuota(){
  const notices=[...document.querySelectorAll('[role="dialog"],[role="alert"],.dialog-wrap,.dialog-container,.dialog-layer,.ui-dialog,.ui-toast,.toast,.toast-content,.toast-message,.boss-toast,.notice-message,.communication-quota,.greet-quota,.chat-quota')].filter(visible);
  for(const notice of notices){
   if(notice.closest('.im-list,.message-list,.job-sec-text,[contenteditable],textarea')||notice.querySelector('.im-list,.message-list,.job-sec-text'))continue;
   const message=text(notice);
   if(!/(?:今日|今天)/.test(message)||!/沟通/.test(message))continue;
   const count=message.match(/(?:今天|今日)(?:已|已经)?与\s*(\d+)\s*位\s*BOSS\s*沟通/i)||message.match(/(?:今天|今日)(?:已|已经)?沟通(?:了)?\s*(\d+)\s*(?:位|人|个)(?:\s*BOSS)?/i);
   const left=message.match(/(?:还可|剩余|还能)[^\d。！？]{0,12}(\d+)\s*(?:次|人|位)/);
   if(!count&&!left)continue;
   const used=count?Number(count[1]):null,remaining=left?Number(left[1]):null;
   if([used,remaining].some(n=>n!==null&&n>10000))continue;
   let seen=quotaNotices.get(notice);
   if(!seen||seen.message!==message){seen={used,remaining,message:message.slice(0,500),accountId:accountId(),day:new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date())};quotaNotices.set(notice,seen);}
   return seen;
  }
  return null;
 }
 function communicationLimit(){
  const notices=[...document.querySelectorAll('[role="dialog"],[role="alert"],.dialog-wrap,.dialog-container,.dialog-layer,.ui-dialog,.ui-toast,.toast,.toast-content,.toast-message,.boss-toast,.notice-message')].filter(visible);
  for(const notice of notices){
   if(notice.closest('.im-list,.message-list,.job-sec-text,[contenteditable],textarea')||notice.querySelector('.im-list,.message-list,.job-sec-text'))continue;
   const value=text(notice);
   const title=value.match(/(?:您|你)?(?:今日|今天)?(?:已|已经)?达到(?:今日|今天|每日)?沟通上限|(?:今日|今天)(?:的)?沟通(?:次数|人数)?(?:已)?(?:达上限|用完)/)?.[0];
   const detail=value.match(/(?:您|你)?(?:今天|今日)已与\s*\d+\s*位\s*BOSS沟通[，,。\s]*(?:休息一下[，,。\s]*)?(?:明天再来吧[～~！!。]*)?/i)?.[0];
   // A count reminder (e.g. 120 contacted, 30 remaining) is not an exhausted quota.
   if(title||(detail&&/明天再来/.test(detail))){
    const message=value.slice(0,500);
    let seen=limitNotices.get(notice);
    if(!seen||seen.message!==message){seen={message,accountId:accountId(),day:new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date())};limitNotices.set(notice,seen);}
    return{code:'BOSS_CONTACT_LIMIT',...seen};
   }
  }
  const quota=communicationQuota();
  if(quota?.remaining===0){const{used,remaining,...evidence}=quota;return{code:'BOSS_CONTACT_LIMIT',...evidence};}
  return null;
 }
 function checkContactLimit(){const limit=communicationLimit();if(limit)throw Object.assign(new Error(limit.message),{code:limit.code,meta:{day:limit.day}});}
 function session(){
  if(!['www.zhipin.com','zhipin.com'].includes(location.hostname))return{ok:true,data:{state:'loading'}};
  const restriction=accessRestriction();
  if(restriction)return{ok:true,data:{state:'access_restricted',accessGuard:restriction}};
  if(verificationRequired())return{ok:true,data:{state:'verification_required'}};
  const account=[...document.querySelectorAll('.user-nav .nav-figure,.user-nav .user-name,.user-nav .geek-name,.user-nav .user-avatar,.user-nav a[href*="/web/geek/resume"]')].some(e=>visible(e)&&(e.matches('.nav-figure,.user-name,.geek-name,.user-avatar')&&(text(e)||e.querySelector('img'))||/^(简历|我的简历|在线简历|个人中心|账号与安全)$/.test(text(e))));
  const form=[...document.querySelectorAll('.sign-form,.login-dialog,.login-register')].some(e=>visible(e)&&/扫码|手机号|验证码|密码登录|微信登录/.test(text(e)));
  if(form)return{ok:true,data:{state:'waiting_login'}};
  if(account)return{ok:true,data:{state:'connected',...(accountId()?{accountId:accountId()}: {})}};
  const login=[...document.querySelectorAll('.user-nav a,.header-login-btn,.btn-sign,.btn-login')].some(e=>visible(e)&&/^(登录|登录[\s/／·]*注册|注册[\s/／·]*登录)$/.test(text(e)));
  return{ok:true,data:{state:login?'waiting_login':'loading'}};
 }
 function guard(){
  if(!['www.zhipin.com','zhipin.com'].includes(location.hostname))throw Object.assign(new Error('当前页面不是 BOSS'),{code:'WRONG_PAGE'});
  const info=session().data,state=info.state;
  if(state==='access_restricted')throw Object.assign(new Error(info.accessGuard.message),{code:'BOSS_ACCESS_RESTRICTED',meta:info.accessGuard});
  if(state==='verification_required')throw Object.assign(new Error('BOSS 页面需要安全验证，请在浏览器中完成后继续'),{code:'VERIFICATION_REQUIRED'});
  if(state==='waiting_login')throw Object.assign(new Error('当前操作页面显示登录入口，请核实该窗口的登录状态'),{code:'LOGIN_REQUIRED'});
 }
 function foreground(){if(document.visibilityState==='hidden')throw Object.assign(new Error('操作标签页已切到后台，本轮读取已暂停；切回后点击继续'),{code:'PAGE_NOT_ACTIVE'});}
 function detailContext(args){guard();foreground();if(args?.url&&new URL(args.url).pathname!==location.pathname)throw Object.assign(new Error('详情页已切换，未保存其他岗位内容；请确认页面后继续'),{code:'PAGE_CHANGED'});}
 // Current kanzhun-mix salary font maps U+E031..U+E03A to 0..9.
 // Keep the stored salary equal to the visible glyphs (e.g. E032 E036 = 15).
 function salaryDigits(value){return value.replace(/[\ue031-\ue03a]/g,c=>String(c.charCodeAt(0)-0xe031));}
 function salary(value){return salaryDigits(value).match(/\d+(?:\.\d+)?\s*[-–~]\s*\d+(?:\.\d+)?\s*[kK万](?:[·•]\d+薪)?/)?.[0]||'';}
 function cardRefs(){const result=[],seen=new Set();for(const card of document.querySelectorAll('.job-card-wrapper,.job-card-wrap,.job-card-box,[class*="job-card-wrapper"]')){if(!visible(card))continue;const a=card.querySelector('a[href*="job_detail"]');if(!a)continue;const url=new URL(a.href),externalId=url.pathname;if(seen.has(externalId))continue;seen.add(externalId);result.push({card,externalId,url:a.href});}return result;}
 function cardData(ref){const {card,externalId,url}=ref,title=pick(card,['.job-name','.job-title','[class*="job-name"]']);if(!title)return null;const raw=text(card),company=pick(card,['.company-name','.brand-name','[class*="company-name"]']),compactCompany=!company&&!!card.closest('.job-card-wrap'),tags=[...card.querySelectorAll('.tag-list li')].map(text),companySizeText=pick(card,['.company-size','.company-scale','[class*="company-size"]','[class*="scale"]'])||tags.find(t=>/\d[\d,\.]*\s*(?:人|人以上)/.test(t))||'';return{externalId,platform:'boss',title,company:company||(compactCompany?pick(card,['.boss-info .boss-name']):''),companySizeText,city:pick(card,['.job-area','[class*="job-area"]','.company-location']),salaryText:salaryDigits(pick(card,['.job-salary','.salary','[class*="job-salary"]']))||salary(raw),description:pick(card,['.job-info','.job-card-footer','[class*="job-tags"]']),url,recruiter:compactCompany?'':pick(card,['.boss-name','.boss-info [class*="name"]']),recruiterId:card.dataset.bossId||'',activeText:pick(card,['.boss-active','.boss-online','[class*="active-text"]']),experience:tags.find(t=>/年|经验不限|应届|在校|实习/.test(t))||'',education:tags.find(t=>/博士|硕士|本科|大专|高中|中专|学历不限/.test(t))||''};}
 // Pace actions that can load more data. Receipt/DOM polling does not need a
 // long wait because it does not navigate, click or request additional rows.
 const stepBase=args=>Number.isFinite(args?._pacing?.scrollIntervalMs)?Math.max(0,args._pacing.scrollIntervalMs):20000;
 const variation=args=>Number.isFinite(args?._pacing?.waitVariationRatio)?Math.min(1,Math.max(0,args._pacing.waitVariationRatio)):1;
 // Budget with the longest possible wait; draw only when actually waiting.
 const stepDelay=args=>stepBase(args)*(1+variation(args));
 async function pacedStep(args){guard();foreground();const base=stepBase(args);await sleep(Math.ceil(base+(stepDelay(args)-base)*Math.random()));guard();foreground();}
 function searchContainer(){let e=document.querySelector('.job-card-box,.job-card-wrapper,.job-card-wrap')?.parentElement;while(e&&!(e.scrollHeight>e.clientHeight+20&&/auto|scroll/.test(getComputedStyle(e).overflowY)))e=e.parentElement;return e||document.scrollingElement||document.documentElement;}
 const scrollDistance=target=>Math.max(1,Math.floor((target.clientHeight||window.innerHeight||600)*.95));
 function mountedListTop(container,card){
  if(!card||!container.contains(card)||!container.clientHeight)return 0;
  const viewportTop=container===document.scrollingElement||container===document.documentElement?0:container.getBoundingClientRect().top+container.clientTop;
  // The cards up to this point have already been read from the DOM. Move to
  // their end in one paced action, without jumping into unmounted content.
  return Math.min(container.scrollHeight-container.clientHeight,
   container.scrollTop+card.getBoundingClientRect().bottom-viewportTop-container.clientHeight);
 }
 const canScrollMore=target=>target.scrollTop+target.clientHeight<target.scrollHeight-8;
 function nextPage(){return [...document.querySelectorAll('.options-pages a,.pagination-next,[aria-label="下一页"],.ui-icon-arrow-right')].find(e=>visible(e)&&!e.closest('.disabled,[disabled],[aria-disabled="true"]')&&(e.matches('.pagination-next,[aria-label="下一页"]')||text(e)==='下一页'||e.closest('.options-pages,.pagination')));}
 function searchEmpty(){return /(?:暂无|没有找到|未找到|没有搜索到|未搜索到|暂未找到|暂时没有|没有)[^。！？\n]{0,18}(?:职位|岗位)/.test(text(document.body));}
 function searchEnd(){return [...document.querySelectorAll(':is(.job-list-box,.job-list-container) :is(.no-more,.list-end,.job-list-end,.load-more-text),.job-list-end')].some(e=>visible(e)&&/^(?:(?:暂时)?没有更多(?:职位|岗位|结果|了)*|已(?:经)?到底(?:了)?|已(?:经)?显示全部(?:职位|岗位|结果))[。！!…]*$/.test(text(e)));}
 async function search(args){
  if(args.maxJobs===0)return{ok:true,data:[],message:'本组待核实岗位已达到目标',meta:{stopReason:'target_reached',target:0,loads:0}};
  const found=new Map(),observedJobs=new Map(),excluded=new Set(args.excludeIds||[]),observed=new Set(),duplicateIds=new Set();
  // Each scroll or click has a local wait; the backend paces whole batches.
  const target=Math.min(600,Math.max(1,Number(args.maxJobs)||150));
  const configuredActions=Number(args?._pacing?.maxSearchLoadActions);
  const actionLimit=Math.min(20,Math.max(1,Number.isFinite(configuredActions)?configuredActions:20));
  // maxPages is the caller's requested number of additional list actions;
  // keep the initial mounted viewport separate from that budget.
  const maxLoads=Math.min(1+actionLimit,Math.max(1,(Number(args.maxPages)||actionLimit)+1));
  let loads=1,stopReason='',tailIds=[],lastCard=null,successfulLoads=0,failedLoads=0,stationaryBottomLoads=0;
  const steps=[];
  const receipt=(action,phase,extra={})=>{steps.push({seq:steps.length+1,at:new Date().toISOString(),action,phase,loads,collected:found.size,uniqueObserved:observed.size,scrollTop:Number(searchContainer().scrollTop)||0,tailIds:[...tailIds],...extra});};
  let observedCards=0,repeatedScans=0,scrollTopBefore=0,scrollTopAfter=0,bottomRetry=null;
  const maxActionWait=Math.max(0,maxLoads-1)*stepDelay(args);
  const deadline=Date.now()+Math.max(45000,maxActionWait+(maxLoads-1)*5000+5000);
  const positionKey=String(args.cursorKey||args.query||location.href);
  const samePositionKey=searchPositionKey===positionKey;
  const priorCursor='cursor' in args?args.cursor:(samePositionKey?searchProgress?.cursor:null);
  if(!samePositionKey){
   searchPositionKey=positionKey;
   searchPositionRestored=false;
  }
  searchStaleLoads=priorCursor?.url===location.href?Math.max(0,Number(priorCursor.staleLoads)||0):0;
  searchProgress={data:[],collected:0,target,loads,cancelled:false,stopReason:'',successfulLoads,failedLoads,steps};
  receipt('read','started',{query:args.query,target,adapterVersion});
  // Save where the DOM actually is. A requested but clamped scroll position
  // must never be persisted as though it had been reached.
  const cursor=()=>({url:location.href,scrollTop:Math.max(0,Number(searchContainer().scrollTop)||0),tailIds,staleLoads:searchStaleLoads});
  const read=()=>{const refs=cardRefs();lastCard=refs.at(-1)?.card;tailIds=refs.slice(-12).map(ref=>ref.externalId);for(const ref of refs){observedCards++;if(observed.has(ref.externalId))repeatedScans++;if(excluded.has(ref.externalId))duplicateIds.add(ref.externalId);observed.add(ref.externalId);let job=observedJobs.get(ref.externalId);if(!job?.company){job=cardData(ref);if(job)observedJobs.set(job.externalId,job);}if(excluded.has(ref.externalId)||found.has(ref.externalId)||found.size>=target)continue;if(job)found.set(job.externalId,job);}Object.assign(searchProgress,{data:[...found.values()],observedData:[...observedJobs.values()],collected:found.size,loads,cursor:cursor(),observed:observedCards,uniqueObserved:observed.size,recognizedCards:observedJobs.size,unreadableCards:Math.max(0,observed.size-observedJobs.size),duplicates:duplicateIds.size,repeatedScans,scrollTopBefore,scrollTopAfter});};
  const moveScroll=(container,top)=>{const beforeTop=Number(container.scrollTop)||0;container.scrollTop=top;const afterTop=Number(container.scrollTop)||0;if(afterTop!==beforeTop)container.dispatchEvent(new Event('scroll',{bubbles:true}));return afterTop;};
  const checkRead=()=>{guard();foreground();if(searchProgress.cancelled)throw Object.assign(new Error('岗位收集已暂停，已读取的岗位保留'),{code:'READ_PAUSED'});};
  checkRead();
  const settle=async (before,polls=20)=>{for(let i=0;i<polls;i++){checkRead();read();if(JSON.stringify(tailIds)!==before)return;await sleep(250);}checkRead();};
  const afterScroll=async (container,oldTop,before,beforeObserved,beforeFound)=>{
   const movingWithinList=()=>container.scrollTop>oldTop&&canScrollMore(container);
   // Crossing mounted cards rarely changes the DOM. Save the full lazy-load
   // wait for the bottom or a scroll that did not move.
   scrollTopBefore=oldTop;loads++;await settle(before,movingWithinList()?2:20);read();
   const loadedNew=found.size>beforeFound||observed.size>beforeObserved;
   if(loadedNew)successfulLoads++;else failedLoads++;
   searchStaleLoads=loadedNew||movingWithinList()?0:searchStaleLoads+1;
   // A real viewport pinned at the same bottom cannot trigger more loading
   // by repeatedly assigning the same position. Keep this distinct from exhaustion.
   const pinned=container.clientHeight>0&&container.scrollHeight>0&&!canScrollMore(container)&&Math.abs(container.scrollTop-oldTop)<1;
   stationaryBottomLoads=!loadedNew&&pinned&&JSON.stringify(tailIds)===before?stationaryBottomLoads+1:0;
   scrollTopAfter=Number(container.scrollTop)||0;
   Object.assign(searchProgress,{successfulLoads,failedLoads,cursor:cursor(),observed:observedCards,uniqueObserved:observed.size,duplicates:duplicateIds.size,repeatedScans,scrollTopBefore,scrollTopAfter});
   // BOSS does not expose a reliable end-of-list marker on every result page.
   // When the viewport is pinned at the bottom and no new card arrived, move
   // up once and return to the bottom before deciding that this query is done.
   // This catches lazy-load handlers that only fire after the scroll position
   // changes. The retry is one paced action so it remains part of the normal
   // access budget and is visible in the batch receipt.
   if(!loadedNew&&!movingWithinList()&&!canScrollMore(container)){
    const retryFrom=Number(container.scrollTop)||0;
    const retreat=Math.max(1,Math.floor((container.clientHeight||window.innerHeight||600)*.55));
    const retryTop=Math.max(0,retryFrom-retreat);
    if(retryTop<retryFrom){
     const retryBefore=JSON.stringify(tailIds),retryObserved=observed.size,retryFound=found.size;
     receipt('bottom_retry','started',{from:retryFrom,to:retryTop});await pacedStep(args);checkRead();moveScroll(container,retryTop);await sleep(300);checkRead();
     const maxTop=Math.max(retryFrom,Number(container.scrollHeight||0)-Number(container.clientHeight||0));
     moveScroll(container,Math.min(maxTop,Math.max(retryFrom,retryTop+scrollDistance(container))));
     await settle(retryBefore,20);read();loads++;
     const retryLoaded=found.size>retryFound||observed.size>retryObserved;
     if(retryLoaded)successfulLoads++;else failedLoads++;
     scrollTopAfter=Number(container.scrollTop)||0;
     bottomRetry={attempted:true,from:retryFrom,to:scrollTopAfter,loadedNew:retryLoaded};
     receipt('bottom_retry','completed',bottomRetry);
     searchStaleLoads=retryLoaded?0:searchStaleLoads+1;
     Object.assign(searchProgress,{successfulLoads,failedLoads,cursor:cursor(),observed:observedCards,uniqueObserved:observed.size,duplicates:duplicateIds.size,repeatedScans,scrollTopBefore,scrollTopAfter});
     if(!retryLoaded&&!canScrollMore(container)&&!nextPage())return {noMore:true,retry:bottomRetry};
    }
   }
   return {noMore:false,retry:bottomRetry};
  };
  read();
  if(canScrollMore(searchContainer())||(tailIds.length&&JSON.stringify(priorCursor?.tailIds)!==JSON.stringify(tailIds)))searchStaleLoads=0;
  if(found.size<target&&!searchPositionRestored&&maxLoads>1){
   const top=Number(args.cursor?.scrollTop)||0;
   if(top>Number(searchContainer().scrollTop||0)){
    const container=searchContainer(),before=JSON.stringify(tailIds),beforeFound=found.size,beforeObserved=observed.size;
    await pacedStep(args);checkRead();read();
    if(found.size<target){
     const oldTop=container.scrollTop;
     receipt('restore_scroll','started',{from:oldTop,target:top});
     moveScroll(container,Math.min(top,Math.max(oldTop+scrollDistance(container),mountedListTop(container,lastCard))));
     await afterScroll(container,oldTop,before,beforeObserved,beforeFound);
     receipt('restore_scroll','completed');
    }
   }
  }
  searchPositionRestored=true;
  for(let step=0;step<maxLoads*3;step++){
   checkRead();
   read();
   if(found.size>=target){stopReason='target_reached';break;}
   if(searchEmpty()&&!observed.size){stopReason='no_more_results';break;}
   if(!canScrollMore(searchContainer())&&searchEnd()&&!nextPage()){stopReason='no_more_results';break;}
   if(searchStaleLoads>=actionLimit&&!canScrollMore(searchContainer())&&!nextPage()){stopReason='loading_stalled';break;}
   if(loads>=maxLoads||Date.now()+stepDelay(args)>deadline){stopReason='load_limit';break;}
   const observedBeforeWait=observed.size;
   receipt('load_wait','started');await pacedStep(args);checkRead();read();
   receipt('load_wait','completed');
   if(observed.size>observedBeforeWait){searchStaleLoads=0;stationaryBottomLoads=0;continue;}
   if(found.size>=target){stopReason='target_reached';break;}
   if(searchEmpty()&&!observed.size){stopReason='no_more_results';break;}
   const container=searchContainer();
   const atBottom=!canScrollMore(container),next=atBottom?nextPage():null;
   if(atBottom&&!next&&searchEnd()){stopReason='no_more_results';break;}
   const before=JSON.stringify(tailIds),beforeObserved=observed.size,beforeFound=found.size;
   if(next&&searchStaleLoads>=1){
    receipt('next_page','started');next.click();loads++;await settle(before);read();receipt('next_page','completed',{loadedNew:observed.size>beforeObserved});
    if(found.size>beforeFound||observed.size>beforeObserved)successfulLoads++;else failedLoads++;
    if(JSON.stringify(tailIds)===before&&observed.size===beforeObserved){stopReason='loading_stalled';break;}
    searchStaleLoads=0;stationaryBottomLoads=0;
    continue;
   }
   const oldTop=container.scrollTop;
   receipt('scroll','started',{from:oldTop});
   moveScroll(container,Math.max(oldTop+scrollDistance(container),mountedListTop(container,lastCard)));
   const batch=await afterScroll(container,oldTop,before,beforeObserved,beforeFound);
   receipt('scroll','completed',{from:oldTop,to:container.scrollTop,loadedNew:observed.size>beforeObserved,newCards:found.size-beforeFound});
   if(batch?.noMore){stopReason='no_more_results';break;}
  }
  read();searchProgress.stopReason=stopReason||(found.size>=target?'target_reached':'load_limit');
  if(!found.size&&(!args.allowEmpty||(!observed.size&&!searchEmpty())))throw new Error('未识别到新的岗位列表，请确认搜索结果、登录状态与页面结构');
  searchProgress.successfulLoads=successfulLoads;searchProgress.failedLoads=failedLoads;
  receipt('read','completed',{stopReason:searchProgress.stopReason,successfulLoads,failedLoads});
  return{ok:true,data:[...found.values()],observedData:[...observedJobs.values()],message:`已读取 ${found.size} 个岗位列表项`,meta:{steps,adapterVersion,stopReason:searchProgress.stopReason,target,loads,loadActions:loads-1,successfulLoads,failedLoads,observed:observedCards,uniqueObserved:observed.size,recognizedCards:observedJobs.size,unreadableCards:Math.max(0,observed.size-observedJobs.size),duplicateCount:duplicateIds.size,repeatedScanCount:repeatedScans,newCards:found.size,scrollTopBefore,scrollTopAfter,bottomRetry,endEvidence:searchProgress.stopReason==='no_more_results'?(bottomRetry?.loadedNew===false?'bottom_retry_no_new':'page_marker_or_empty'):undefined,cursor:cursor()}};
 }
 async function detail(args){detailContext(args);for(let i=0;i<15;i++){if(document.querySelector('.job-sec-text,.job-detail-section,.job-detail-description'))break;await sleep(400);}detailContext(args);const title=pick(document,['.job-name h1','.name h1','.job-banner h1','h1']);const description=pickParagraph(document,['.job-sec-text','.job-detail-description','.job-detail-section']);if(!title||!description)throw new Error('无法识别完整 JD，请核对详情页');return{ok:true,data:{title,description,company:pick(document,['.sider-company .company-info .name','.sider-company .company-info a[href*="/gongsi/"]','.sider-company .company-info','.business-info-box .company-name span','.business-info .company-name span','.job-banner .company-name']),salaryText:salaryDigits(pick(document,['.job-banner .salary','.job-name .salary','.salary'])),city:pick(document,['.job-area-wrapper .text','.job-area-wrapper','.job-banner .text-city','.job-banner .text-desc']),recruiter:pick(document,['.job-boss-info .name','.boss-info .name']),recruiterId:document.querySelector('[data-boss-id]')?.dataset.bossId||''},message:'已读取完整 JD'};}
 function matches(value,expected){return expected&&value.includes(expected.replace(/[·｜|].*$/,''));}
 const normalized=value=>String(value||'').replace(/\s+/g,' ').trim();
 const same=(value,expected)=>!!expected&&normalized(value)===normalized(expected);
 const actionError=(code,message)=>Object.assign(new Error(message),{code});
 function detailMatches(args){
  if(args.url){try{const expected=new URL(args.url);if(!['www.zhipin.com','zhipin.com'].includes(expected.hostname)||expected.pathname!==location.pathname)return false;}catch{return false;}}
  const title=pick(document,['.job-name h1','.name h1','.job-banner h1','h1']);
  const company=pick(document,['.sider-company .company-info .name','.sider-company .company-info a[href*="/gongsi/"]','.sider-company .company-info','.business-info-box .company-name span','.business-info .company-name span','.job-banner .company-name','.company-info .name','.business-info h4','.company-name']);
  return same(title,args.title)&&same(company,args.company);
 }
 function pageRecruiter(){return recruiterName(text(document.querySelector('.job-boss-info .name')));}
 function recruiterName(value){return(value||'').replace(/\s*(?:刚刚活跃|今日活跃|本周活跃|本月活跃|近期活跃|在线|\d+\s*(?:分钟|小时|天|日|周|月)(?:内|前)?活跃).*$/,'').trim();}
 function fullChatScope(args){
  const target=args._chatTarget;
  const route=new URL(location.href).searchParams;
  if(target&&((route.has('id')&&route.get('id')!==target.recruiterId)||(route.has('jobId')&&route.get('jobId')!==target.jobId)))return null;
  const scopes=[...document.querySelectorAll('.chat-conversation')].filter(visible).filter(scope=>{
   const base=scope.querySelector('.top-info-content .user-info .base-info');
   const recruiter=pick(base||scope,['.name-content .name-text']);
   const company=[...(base?.children||[])].filter(e=>e.tagName==='SPAN'&&!e.matches('.base-title')).map(text);
   const title=pick(scope,['.top-info-content .chat-position-content .position-name']);
   if(!same(title,args.title)||!company.some(c=>same(c,args.company)))return false;
   if(target)return !!target.recruiterId&&!!target.jobId&&same(target.title,args.title)&&same(target.company,args.company)&&same(recruiterName(recruiter),recruiterName(target.recruiter));
   return !args.recruiter||same(recruiterName(recruiter),recruiterName(args.recruiter));
  });
  return scopes.length===1?scopes[0]:null;
 }
 function chatScope(args){
  if(location.pathname==='/web/geek/chat')return fullChatScope(args);
  const scopes=[...document.querySelectorAll('[class*="chat-conversation"],[class*="chat-window"],[class*="chat-panel"],[class*="chat-wrap"],[class*="chat-container"]')].filter(visible).filter(scope=>{
   const headers=[...scope.querySelectorAll('header,[class*="header"],[class*="job-info"]')].map(text).join(' ');
   return matches(headers,args.company)&&matches(headers,args.title);
  });
  // The detail-page popup has no job title. Bind it to the exact detail URL,
  // page title/company and recruiter instead of weakening the chat header check.
  if(args.url&&detailMatches(args)){
   const recruiter=pageRecruiter();
   for(const scope of document.querySelectorAll('.startchat-dialog')){
    if(!visible(scope))continue;
    const company=pick(scope,['.startchat-title .boss-info .position']).split(/[·•｜|]/)[0];
    if(recruiter&&same(pick(scope,['.startchat-title .boss-info .name']),recruiter)&&same(company,args.company))scopes.push(scope);
   }
  }
  const unique=[...new Set(scopes)].filter(scope=>!scopes.some(other=>other!==scope&&scope.contains(other)));
  return unique.length===1?unique[0]:null;
 }
 function inputIn(scope){const inputs=[...scope.querySelectorAll('[contenteditable="true"],textarea')].filter(visible);return inputs.length===1?inputs[0]:null;}
 function sendIn(scope,allowDisabled=false){
  const buttons=[...scope.querySelectorAll('.send-message,button,a,[role="button"]')].filter(e=>visible(e)&&text(e)==='发送'&&(allowDisabled||(!e.disabled&&e.getAttribute('aria-disabled')!=='true'&&!e.matches('.disable,.disabled'))));
  return buttons.length===1?buttons[0]:null;
 }
 function ownMessages(scope){return [...scope.querySelectorAll(scope.matches('.startchat-dialog')?'.message-list > .message-item':'.item-my,.item-myself,.message-item--right,[data-role="candidate"]')].filter(visible);}
 // querySelector with a selector list returns DOM order, not selector priority.
 // In BOSS full chat, .text wraps both the receipt (送达/已读) and .text-content.
 function messageText(e){for(const selector of ['.text-content','.message-text','.text']){const content=e.querySelector(selector);if(content?.textContent?.trim())return content.textContent;}return '';}
 function matchingMessages(scope,value){return ownMessages(scope).filter(e=>same(messageText(e),value));}
 function deliveryState(e){
  if(e.matches('.sending,.error,.failed')||e.querySelector('.status-loading,.status-error,.status.sending,.status.error,[data-status="sending"],[data-status="failed"]'))return null;
  if(e.querySelector('.message-status.status-read'))return 'read';
  if(e.querySelector('.message-status.status-delivery'))return 'delivery';
  if(e.querySelector('.status.success'))return 'success';
  return null;
 }
 function confirmedMessages(scope,value){return matchingMessages(scope,value).filter(e=>!!deliveryState(e));}
 function deliveryEvidence(scope,value){
  const row=confirmedMessages(scope,value).find(e=>e.dataset.mid||e.dataset.messageId);
  if(!row)return null;
  return{messageId:row.dataset.mid||row.dataset.messageId,status:deliveryState(row),recruiter:pick(scope,['.top-info-content .name-content .name-text']),title:pick(scope,['.top-info-content .position-name']),company:pick(scope,['.top-info-content .base-info > span:not(.base-title)'])};
 }
 const historyPositions=new Map();
 let historyScanPosition=0;
 async function historyEntries(args){
  const key=(recruiter,company)=>JSON.stringify([recruiterName(recruiter),company]);
  const target=key(args.recruiter,args.company);
  const list=document.querySelector('.user-list');
  const scroller=list&&[list,...list.querySelectorAll('*'),list.parentElement].filter(Boolean).find(e=>e.scrollHeight>e.clientHeight+40);
  const check=()=>{guard();if(args._accountId&&accountId()!==args._accountId)throw actionError('BOSS_ACCOUNT_CHANGED','账号发生变化，已停止核实');};
  const inspect=()=>[...document.querySelectorAll('.user-list li')].filter(visible).filter(e=>{
   const box=e.querySelector('.name-box'),recruiter=pick(box||e,['.name-text']);
   const companies=[...(box?.children||[])].filter(e=>e.tagName==='SPAN'&&!e.matches('.name-text')).map(text);
   if(scroller)for(const company of companies)historyPositions.set(key(recruiter,company),scroller.scrollTop);
   return key(recruiter,args.company)===target&&companies.some(company=>same(company,args.company));
  });
  check();let rows=inspect();
  if(rows.length||!scroller)return rows;
  const deadline=Date.now()+stepDelay(args)+5000;
  let moves=0;
  const move=async position=>{check();if(moves||scroller.scrollTop===position)return inspect();await pacedStep(args);check();const delta=Math.max(-scrollDistance(scroller),Math.min(scrollDistance(scroller),position-scroller.scrollTop));scroller.scrollTop+=delta;moves++;scroller.dispatchEvent(new Event('scroll',{bubbles:true}));historyScanPosition=scroller.scrollTop;await sleep(300);check();return inspect();};
  if(historyPositions.has(target)){
   rows=await move(historyPositions.get(target));
   if(rows.length)return rows;
  }
  rows=await move(historyScanPosition);
  if(rows.length)return rows;
  let unchanged=0;
  while(!moves&&Date.now()+stepDelay(args)<=deadline){
   const before=scroller.scrollTop;
   rows=await move(before+Math.max(1,scroller.clientHeight*.8));
   historyScanPosition=scroller.scrollTop;
   if(rows.length)return rows;
   if(scroller.scrollTop===before){await sleep(300);check();if(++unchanged>=2){historyScanPosition=0;break;}}else unchanged=0;
  }
  // A virtual list only mounts the current rows. An incomplete scan is unknown,
  // never proof that the recruiter was not contacted. Cache positions for the batch.
  // Leave the cursor in place instead of causing another virtual-list load.
  return [];
 }
 async function greetRecheck(args){
  // Read existing conversations only. Never open "立即沟通", type, or send.
  if(location.pathname!=='/web/geek/chat'||!args.recruiter||!args.text)return{ok:false,code:'CHAT_HISTORY_REQUIRED',message:'请打开 BOSS 聊天记录后自动核实'};
  const target=args._chatTarget,verify={...args,_chatTarget:undefined};
  const rows=await historyEntries(args);
  if(rows.length!==1)return{ok:false,code:'CHAT_HISTORY_NOT_UNIQUE',message:'尚未找到唯一匹配的历史会话，保留待核实'};
  const entry=rows[0].querySelector('.friend-content');
  if(!entry)return{ok:false,code:'CHAT_HISTORY_REQUIRED',message:'未找到历史会话入口，保留待核实'};
  if(!fullChatScope(verify)){await pacedStep(args);guard();entry.click();}
  for(let i=0;i<20;i++){
   await sleep(300);guard();
   if(args._accountId&&accountId()!==args._accountId)throw actionError('BOSS_ACCOUNT_CHANGED','账号发生变化，已停止核实');
   const scope=fullChatScope(verify);
   if(!scope)continue;
   const evidence=deliveryEvidence(scope,args.text);
   if(evidence)return{ok:true,message:'已自动核实原招呼的 BOSS 送达/已读记录',meta:{delivery:evidence,...(target?{chatTarget:target}:{})}};
   if(matchingMessages(scope,args.text).some(e=>e.querySelector('.status-error,.status.error')))break;
  }
  return{ok:false,code:'CHAT_SEND_UNCONFIRMED',message:'尚未取得原招呼的送达/已读记录，保留待核实，不会重发'};
 }
 function greetingContinuation(){
  const dialogs=[...document.querySelectorAll('.dialog-wrap,[role="dialog"]')].filter(e=>visible(e)&&/已向BOSS发送消息/.test(text(e)));
  const buttons=[...new Set(dialogs.flatMap(e=>[...e.querySelectorAll('button,a,[role="button"],.btn')]))].filter(e=>visible(e)&&text(e)==='继续沟通');
  return buttons.length===1?buttons[0]:null;
 }
 function greetStatus(args){
  const scope=chatScope(args),input=scope&&inputIn(scope);
  return{ok:true,data:{detailMatches:detailMatches(args),chatReady:!!input,continuationReady:!!greetingContinuation(),sendControlPresent:!!scope&&!!sendIn(scope,true),draftPresent:!!input&&!!(input.isContentEditable?text(input):input.value.trim()),alreadySent:!!scope&&confirmedMessages(scope,args.text).length>0}};
 }
 function greetingEntry(){
  const buttons=[...document.querySelectorAll('a,button,[role="button"]')].filter(e=>visible(e)&&/^(立即沟通|继续沟通|立即聊聊)$/.test(text(e))&&!e.matches('.disable,.disabled,.btn-disabled'));
  if(buttons.length!==1)throw actionError('CHAT_ENTRY_MISSING','未找到唯一可用的沟通入口');
  return buttons[0];
 }
 function greetPrepare(args){
  if(!args.text?.trim())throw actionError('GREETING_EMPTY','招呼语为空，已停止发送');
  if(!detailMatches(args))throw actionError('CHAT_TARGET_MISMATCH','详情页岗位、公司或链接与任务不一致，已停止');
  const recruiter=pageRecruiter();
  if(!recruiter)throw actionError('CHAT_TARGET_MISMATCH','无法核实详情页的招聘方，已停止');
  const scope=chatScope(args),input=scope&&inputIn(scope);
  if(!input&&[...document.querySelectorAll('.startchat-dialog')].some(visible))throw actionError('CHAT_TARGET_MISMATCH','当前聊天弹窗的招聘方与目标岗位不一致或无法唯一核实，已停止');
  const entry=input?null:greetingEntry(),target={recruiter,title:args.title,company:args.company};
  const redirect=entry?.getAttribute('redirect-url');
  if(redirect){
   const url=new URL(redirect,location.origin);
   if(url.protocol!=='https:'||!['www.zhipin.com','zhipin.com'].includes(url.hostname)||url.pathname!=='/web/geek/chat')throw actionError('CHAT_TARGET_MISMATCH','沟通入口不是 BOSS 的目标聊天页，已停止');
   target.recruiterId=url.searchParams.get('id')||'';target.jobId=url.searchParams.get('jobId')||'';
  }
  return{ok:true,data:{chatTarget:target,chatReady:!!input}};
 }
 function greetOpen(args){
  const prepared=greetPrepare(args),target=prepared.data.chatTarget;
  if(!args._chatTarget||Object.keys(target).some(k=>target[k]!==args._chatTarget[k]))throw actionError('CHAT_TARGET_MISMATCH','沟通入口的目标已变化，已停止');
  if(prepared.data.chatReady)return{ok:true};
  sideEffect=true;greetingEntry().click();
  return{ok:true,message:'已打开沟通入口，等待核实目标会话'};
 }
 function greetContinue(args){
  if(!detailMatches(args)||!same(pageRecruiter(),recruiterName(args._chatTarget?.recruiter)))throw actionError('CHAT_TARGET_MISMATCH','无法核实继续沟通的岗位与招聘方，已停止');
  const button=greetingContinuation();
  if(!button)throw actionError('CHAT_ENTRY_MISSING','未找到平台已发送提示中的继续沟通按钮');
  sideEffect=true;button.click();return{ok:true};
 }
 async function greetFinish(args){
  guard();
  if(!args.text?.trim())throw actionError('GREETING_EMPTY','招呼语为空，已停止发送');
  const scope=chatScope(args),input=scope&&inputIn(scope);
  if(!scope||!input)throw actionError('CHAT_INPUT_MISSING','沟通入口已打开，但无法核实目标聊天框；招呼语尚未填入，请检查 BOSS 页面');
  if(confirmedMessages(scope,args.text).length)return{ok:true,message:'当前会话已有相同招呼语的成功发送记录，未重复发送'};
  if(matchingMessages(scope,args.text).length)return{ok:false,uncertain:true,code:'CHAT_PREVIOUS_UNCONFIRMED',message:'当前会话已有相同招呼语，但送达状态尚未确认；请核实，系统不会重复发送'};
  if(text(input)||input.value?.trim())throw actionError('CHAT_DRAFT_PRESENT','聊天框已有草稿，请处理后重试');
  if(input.isContentEditable){input.focus();input.textContent=args.text;input.dispatchEvent(new InputEvent('input',{bubbles:true,inputType:'insertText',data:args.text}));}else{const setter=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value')?.set;setter?.call(input,args.text);input.dispatchEvent(new Event('input',{bubbles:true}));}
  await sleep(300);
  const draft=input.isContentEditable?input.textContent.trim():input.value.trim();
  if(draft!==args.text.trim())throw actionError('CHAT_DRAFT_MISMATCH','招呼语未完整填入，已停止');
  if(chatScope(args)!==scope)throw actionError('CHAT_TARGET_MISMATCH','填写期间聊天对象发生变化，已停止发送');
  guard();
  checkContactLimit();
  const send=sendIn(scope);
  if(!send)throw actionError('CHAT_SEND_DISABLED','目标聊天框的发送按钮不可用；招呼语已保留在草稿中');
  sideEffect=true;sendAttempted=true;send.click();
  for(let i=0;i<30;i++){
   await sleep(400);guard();
   if(chatScope(args)!==scope)return{ok:false,uncertain:true,code:'CHAT_TARGET_CHANGED',message:'发送期间聊天页面发生变化，发送结果待核实，不会自动重发'};
   if(confirmedMessages(scope,args.text).length)return{ok:true,message:'已核实招呼语内容及平台的发送成功记录',meta:{delivery:deliveryEvidence(scope,args.text)}};
   checkContactLimit();
   if(matchingMessages(scope,args.text).some(e=>e.querySelector('.status.error,.message-status.status-error')))return{ok:false,uncertain:true,code:'CHAT_SEND_FAILED',message:'BOSS 将这条招呼标记为发送失败，请核实后再决定是否重试'};
  }
  return{ok:false,uncertain:true,code:'CHAT_SEND_UNCONFIRMED',message:'已点击发送，但 BOSS 尚未显示这条招呼的成功记录。请核实，系统不会自动重发'};
 }
 async function greet(args){
  const prepared=greetPrepare(args),next={...args,_chatTarget:prepared.data.chatTarget};
  if(!prepared.data.chatReady){
   greetOpen(next);
   for(let i=0;i<35;i++){guard();checkContactLimit();if(greetStatus(next).data.chatReady)break;await sleep(400);}
  }
  return greetFinish(next);
 }
 function hash(s){let h=2166136261;for(let i=0;i<s.length;i++)h=Math.imul(h^s.charCodeAt(i),16777619);return(h>>>0).toString(16);}
 async function messages(args){
  guard();
  const rows=[],skipped=[],started=Date.now(),jobs=args.jobs||[];
  const entries=()=>[...document.querySelectorAll('.user-list li,.chat-list li,.session-list li,[class*="session-item"]')].filter(visible);
  const entryMatches=(entry,job)=>{
   const box=entry.querySelector('.name-box');
   if(box){
    const recruiter=pick(box,['.name-text']);
    const companies=[...box.children].filter(e=>e.tagName==='SPAN'&&!e.matches('.name-text')).map(text);
    return companies.some(c=>same(c,job.company))&&(!job.recruiter||same(recruiterName(recruiter),recruiterName(job.recruiter)));
   }
   const company=pick(entry,['.company-name','[data-company]']);
   const recruiter=pick(entry,['.name-text','.boss-name','[data-recruiter]']);
   return same(company,job.company)&&(!job.recruiter||same(recruiterName(recruiter),recruiterName(job.recruiter)));
  };
  // Wait for BOSS to mount its chat UI after opening a new tab.
  for(let i=0;i<40&&!entries().length&&!jobs.some(job=>chatScope(job));i++){await sleep(150);guard();}
  // Load a bounded part of the conversation list. A missing row is reported as
  // unchecked rather than being treated as an HR who has not replied.
  const list=document.querySelector('.user-list,.chat-list,.session-list');
  const scroller=list&&([list,...[...list.querySelectorAll('*')].filter(e=>e.scrollHeight>e.clientHeight+40),list.parentElement].filter(Boolean).find(e=>e.scrollHeight>e.clientHeight+40));
  if(scroller){
   for(let i=0;i<8&&Date.now()+stepDelay(args)-started<=60000;i++){
    await pacedStep(args);guard();scroller.scrollTop+=scrollDistance(scroller);scroller.dispatchEvent(new Event('scroll',{bubbles:true}));await sleep(300);guard();
    if(entries().length>=jobs.length)break;
   }
  }
  for(const job of jobs){
   guard();
   if(args._accountId&&accountId()!==args._accountId)throw actionError('BOSS_ACCOUNT_CHANGED','BOSS 账号发生变化，请重新检查回复');
   if(Date.now()-started>65000){skipped.push(...jobs.slice(rows.length+skipped.length).map(j=>({jobId:j.id,reason:'本轮读取时间已到，请再次检查'})));break;}
   let scope=chatScope(job);
   if(!scope){
    const selected=entries().filter(e=>entryMatches(e,job));
    if(selected.length!==1){skipped.push({jobId:job.id,reason:selected.length?'同名招聘方不唯一，未读取':'当前聊天列表未找到对应招聘方'});continue;}
    await pacedStep(args);guard();(selected[0].querySelector('.friend-content')||selected[0]).click();
    for(let i=0;i<10;i++){await sleep(150);guard();scope=chatScope(job);if(scope)break;}
   }
   if(!scope){skipped.push({jobId:job.id,reason:'聊天页岗位、公司或招聘方未能对应'});continue;}
   await sleep(150);
   if(chatScope(job)!==scope){skipped.push({jobId:job.id,reason:'读取期间聊天对象发生变化'});continue;}
   const messages=[...scope.querySelectorAll('.item-friend,.item-my,.item-myself,.message-item--left,.message-item--right,[data-role="recruiter"],[data-role="candidate"]')].filter(visible).map(e=>{
    const role=e.matches('.item-my,.item-myself,.message-item--right,[data-role="candidate"]')?'candidate':'recruiter';
    const value=messageText(e)||text(e),stamp=e.dataset.time||'';
    return{id:e.dataset.mid||e.dataset.messageId||hash(job.id+'|'+role+'|'+value+'|'+stamp),role,text:value,at:stamp&&Number.isFinite(Date.parse(stamp))?new Date(stamp).toISOString():new Date().toISOString()};
   }).filter(m=>m.text&&(m.role!=='recruiter'||!/你与该职位竞争者|优秀竞争者会|查看.{0,4}竞争力分析/.test(m.text)));
   if(!messages.length){skipped.push({jobId:job.id,reason:'聊天记录尚未加载或没有可读取的文字'});continue;}
   rows.push({jobId:job.id,messages});
  }
  const meta={checked:rows.length,total:jobs.length,skipped};
  if(!rows.length)return{ok:false,code:'CHAT_HISTORY_UNAVAILABLE',message:'未读到可核实的关联会话，请查看 BOSS 聊天列表后重新检查',meta};
  return{ok:true,data:rows,meta,message:`已检查 ${rows.length}/${jobs.length} 个关联会话${skipped.length?'，'+skipped.length+' 个暂未读到':''}`};
 }
 async function resume(args){guard();const scope=chatScope(args);if(!scope)throw new Error('无法核实附件的目标会话，请打开对应公司和岗位的聊天');const inputs=[...scope.querySelectorAll('input[type="file"]')].filter(e=>!e.accept||e.accept.includes('pdf')||e.accept.includes('*'));if(inputs.length!==1)throw new Error('未找到唯一的会话附件上传入口，请手动投递已生成的 PDF');const bytes=Uint8Array.from(atob(args.base64),c=>c.charCodeAt(0)),file=new File([bytes],args.filename,{type:'application/pdf'}),transfer=new DataTransfer();transfer.items.add(file);inputs[0].files=transfer.files;sideEffect=true;inputs[0].dispatchEvent(new Event('change',{bubbles:true}));await sleep(1500);guard();const dialog=[...document.querySelectorAll('[role="dialog"],.dialog-wrap,.upload-dialog')].find(e=>visible(e)&&text(e).includes(args.filename));if(dialog){const confirm=[...dialog.querySelectorAll('button,a')].find(e=>visible(e)&&/^(发送|确定发送)$/.test(text(e)));if(!confirm)return{ok:false,uncertain:true,message:'附件已选择，但未能确认上传弹窗的发送操作，请手动核对'};confirm.click();}
 for(let i=0;i<20;i++){await sleep(400);guard();const sent=[...scope.querySelectorAll('.item-my,.message-item--right,[data-role="candidate"]')].some(e=>text(e).includes(args.filename));if(sent)return{ok:true,message:`已核实附件 ${args.filename} 的会话发送记录`};}return{ok:false,uncertain:true,message:'附件上传已触发，发送结果待核实，不会自动重试'};}
 window.FKJOBPage={version:adapterVersion,get searchProgress(){return searchProgress;},async execute(action,args){if(action==='session'){const result=session();const limit=communicationLimit();if(limit)result.data.contactLimit=limit;const quota=communicationQuota();if(quota)result.data.communicationQuota=quota;return result;}const write=['greet','greet_open','greet_continue','greet_finish','resume'].includes(action);if(write){sideEffect=false;sendAttempted=false;}try{guard();if(args?._accountId&&accountId()!==args._accountId)throw Object.assign(new Error('BOSS 账号已变化或尚未核实，已停止发送；请重新检测账号后选择联系'),{code:'BOSS_ACCOUNT_CHANGED'});if(action.startsWith('greet')&&action!=='greet_recheck')checkContactLimit();if(action==='contact_limit')return{ok:true,data:communicationLimit(),communicationQuota:communicationQuota()};if(action==='communication_quota')return{ok:true,data:communicationQuota()};if(action==='quota'){const remaining=communicationQuota()?.remaining;return{ok:true,data:remaining==null?null:Math.min(150,remaining)};}if(action==='search_empty')return{ok:true,data:searchEmpty()};if(action==='search')return await search(args);if(action==='detail')return await detail(args);if(action==='greet_recheck')return await greetRecheck(args);if(action==='greet_status')return greetStatus(args);if(action==='greet_prepare')return greetPrepare(args);if(action==='greet_open')return greetOpen(args);if(action==='greet_continue')return greetContinue(args);if(action==='greet_finish')return await greetFinish(args);if(action==='greet')return await greet(args);if(action==='messages')return await messages(args);if(action==='resume')return await resume(args);throw new Error('未知操作');}catch(error){return{ok:false,uncertain:write&&(error.code==='BOSS_CONTACT_LIMIT'?sendAttempted:sideEffect),message:error.message,code:error.code||'ADAPTER_MISMATCH',...(error.meta?{meta:error.meta}:{})};}}};
})();
