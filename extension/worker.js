const API='http://127.0.0.1:4318';let busy=false;
async function api(path,body){const{token}=await chrome.storage.local.get('token');const response=await fetch(API+path,{method:body===undefined?'GET':'POST',headers:{Authorization:'Bearer '+(token||''),'Content-Type':'application/json'},...(body===undefined?{}:{body:JSON.stringify(body)})});const data=await response.json();if(!response.ok)throw new Error(data.error||'连接失败');return data;}
async function waitForLoad(tabId){const start=Date.now();while(Date.now()-start<20000){const tab=await chrome.tabs.get(tabId);if(tab.status==='complete')return;await new Promise(r=>setTimeout(r,350));}throw new Error('页面加载超时');}
async function navigate(tabId,url){const u=new URL(url);if(u.protocol!=='https:'||!['www.zhipin.com','zhipin.com'].includes(u.hostname))throw new Error('执行器只接受 BOSS 的 HTTPS 页面');if(/^\/(?:gongsi|gongsir)\//.test(u.pathname))throw new Error('已关闭公司详情自动访问；筛选仅使用列表与职位 JD 中已有的信息');await chrome.tabs.update(tabId,{url:u.href});await waitForLoad(tabId);}
function searchUrl(args,city){const u=new URL('https://www.zhipin.com/web/geek/jobs');u.searchParams.set('query',args.query);u.searchParams.set('city',city);for(const[k,v]of Object.entries(args.bossFilters||{}))if(v)u.searchParams.set(k,v);return u.href;}
async function invoke(tabId,action,args){await chrome.scripting.executeScript({target:{tabId},world:'MAIN',files:['page.js']});const results=await chrome.scripting.executeScript({target:{tabId},world:'MAIN',func:async(action,args)=>window.FKJOBPage.execute(action,args),args:[action,args]});const result=results[0]?.result;if(!result)throw new Error('页面未返回执行结果');return result;}
async function tick(){if(busy)return{message:'正在执行任务'};busy=true;try{const config=await chrome.storage.local.get(['tabId','connected','token','armed']);if(!config.connected||!config.tabId)return{message:'请先连接 BOSS 标签页'};const local=await api('/api/bridge/access');if(local.accessGuard){await chrome.storage.local.set({armed:false,lastStatus:local.message});return{message:local.message};}if(local.pacing?.waitSeconds>0){await chrome.storage.local.set({lastStatus:local.pacing.message});return{message:local.pacing.message};}const tab=await chrome.tabs.get(config.tabId);if(!tab.url||!/^https:\/\/(?:www\.)?zhipin\.com\//.test(tab.url))throw new Error('已连接的标签页不再是 BOSS 页面');if(tab.active===false){const message='操作标签页已切到后台，请切回 BOSS 后继续';await chrome.storage.local.set({lastStatus:message});return{message};}const session=await invoke(config.tabId,'session',{});const stop=session.data?.accessGuard||(session.data?.state==='verification_required'?{code:'VERIFICATION_REQUIRED',message:'BOSS 页面要求安全验证，请在原窗口完成验证'}:null);if(stop){const paused=await api('/api/bridge/heartbeat',{tabUrl:tab.url,version:'0.1.0',armed:false,accessGuard:stop});await chrome.storage.local.set({armed:false,lastStatus:paused.message});return{message:paused.message};}if(session.data?.state!=='connected')throw new Error('请先在已连接的 BOSS 标签页完成登录或验证');const quota=await invoke(config.tabId,'quota',{}).catch(()=>({data:null}));const heartbeat=await api('/api/bridge/heartbeat',{tabUrl:tab.url,version:'0.1.0',armed:!!config.armed,availableQuota:quota.data,accountId:session.data.accountId||'',contactLimit:session.data.contactLimit||null,communicationQuota:session.data.communicationQuota||null});if(heartbeat.accessGuard){await chrome.storage.local.set({armed:false,lastStatus:heartbeat.message});return{message:heartbeat.message};}const{command}=await api('/api/bridge/next');if(!command)return{message:'已连接，等待工作台任务'};
 let result;
try{if(command.type==='search'){
 const {cityCode,city,query,bossFilters={}}=command.args;
 if(typeof cityCode!=='string'||!/^\d{9}$/.test(cityCode))throw Object.assign(new Error(`未能在 BOSS 直聘的城市选项中识别「${city}」，未执行自动搜索。`),{code:'UNSUPPORTED_CITY'});
 const current=new URL(tab.url);
 const hasFilters=['salary','scale'].every(key=>current.searchParams.get(key)===(bossFilters[key]?String(bossFilters[key]):null));
 if(!/^\/web\/geek\/jobs?$/.test(current.pathname)||current.searchParams.get('query')!==query||current.searchParams.get('city')!==cityCode||!hasFilters){
  await navigate(config.tabId,searchUrl(command.args,cityCode));
  const landed=new URL((await chrome.tabs.get(config.tabId)).url);
  if(!/^https:\/\/(?:www\.)?zhipin\.com$/.test(landed.origin)||landed.searchParams.get('city')!==cityCode)throw Object.assign(new Error(`BOSS 页面未保留「${city}」筛选，已暂停读取。`),{code:'SEARCH_CITY_NOT_APPLIED'});
 }
}
 if((command.type==='detail'||command.type==='greet')&&tab.url!==command.args.url)await navigate(config.tabId,command.args.url);
 if(command.type==='messages'&&!tab.url.includes('/chat'))await navigate(config.tabId,'https://www.zhipin.com/web/geek/chat');
 if(command.type==='resume'&&!tab.url.includes('/chat'))throw new Error('请打开目标招聘方的消息会话，再执行附件投递');
 result=await invoke(config.tabId,command.type,{...command.args,_pacing:local.pacing,...(session.data.accountId?{_accountId:session.data.accountId}:{})});
 }catch(error){result={ok:false,uncertain:['greet','resume'].includes(command.type),code:error.code,message:error.message};}
 await api('/api/bridge/commands/'+command.id+'/result',result);const message=result.message||'任务已完成';await chrome.storage.local.set({lastStatus:message});return{message};
 }catch(error){await chrome.storage.local.set({lastStatus:error.message});return{message:error.message};}finally{busy=false;}}
chrome.runtime.onInstalled.addListener(()=>void chrome.alarms.create('fkjob-tick',{periodInMinutes:.5}));
chrome.runtime.onStartup.addListener(()=>void chrome.alarms.create('fkjob-tick',{periodInMinutes:.5}));
chrome.alarms.onAlarm.addListener(alarm=>{if(alarm.name==='fkjob-tick')void tick();});
chrome.runtime.onMessage.addListener((message,_sender,respond)=>{if(message.type==='TICK'){void tick().then(respond);return true;}return false;});
