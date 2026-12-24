import {useCallback,useState} from "react";
import {deleteHTTPSRoute,putHTTPSRoute,readHTTPSRoutes,readMCPStatus,requestHTTPSIngress,type HTTPSRoute} from "../../api/configuration";
import {useResource} from "../../hooks/useResource";
import {Notice,Skeleton} from "../../components/Shell";
import type {Navigator} from "../../navigation/useNavigation";
import {ConfigBack,ConfigShell,Feedback,message} from "./Common";

const blank:HTTPSRoute={route:"",service:"",port:8000,public:false,body_limit:256*1024*1024,timeout:300};
export function HTTPSRouteEditor({id,navigation}:{id:string;navigation:Navigator}){
  const [serial,setSerial]=useState(0);
  const load=useCallback((signal:AbortSignal)=>readHTTPSRoutes(id,signal),[id,serial]);
  const networkLoad=useCallback((signal:AbortSignal)=>readMCPStatus(signal),[serial]);
  const state=useResource(load,5000);
  const network=useResource(networkLoad,3000);
  const [entry,setEntry]=useState<HTTPSRoute>(blank);
  const [confirmed,setConfirmed]=useState(false);
  const [remove,setRemove]=useState<string|null>(null);
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState<string|null>(null);
  const [success,setSuccess]=useState<string|null>(null);
  const [action,setAction]=useState<"enable_private_apps"|"disable_private_apps"|"enable_public_apps"|"disable_public_apps"|null>(null);
  const change=(partial:Partial<HTTPSRoute>)=>{setEntry(old=>({...old,...partial}));setConfirmed(false);};
  const valid=/^[a-z][a-z0-9_-]{0,62}$/.test(entry.route)&&/^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$/.test(entry.service)&&
    Number.isInteger(entry.port)&&entry.port>=1&&entry.port<=65535&&Number.isInteger(entry.body_limit)&&entry.body_limit>=1&&entry.body_limit<=2*1024**3&&
    Number.isInteger(entry.timeout)&&entry.timeout>=5&&entry.timeout<=3600;
  const run=async(work:()=>Promise<unknown>,done:string)=>{
    if(busy)return;
    setBusy(true);setError(null);setSuccess(null);
    try{await work();setSuccess(done);setConfirmed(false);setRemove(null);setAction(null);setSerial(n=>n+1);}
    catch(e){setError(message(e));}finally{setBusy(false);}
  };
  const status=network.kind==="ready"?network.data:null;
  return <ConfigShell title="HTTPS application routes" id={id} navigation={navigation}>
    <Notice title="Registered project endpoints">Routes imported from project.toml can be customized here. Routes only resolve while this project is active. Declare the TCP port in Compose using expose or ports. The proxy removes the project/route prefix before forwarding. Configure the external base URL if the app generates links or OAuth metadata. Only publish trusted apps with their own authentication.</Notice>
    <div className="section-head">HTTPS ingress (workstation-wide)</div>
    {network.kind==="loading"&&<Skeleton/>}
    {network.kind==="error"&&<Notice title="Network status unavailable" role="alert">{network.error.message}</Notice>}
    {status&&<section className="card">
      <div className="property"><span>Private HTTPS</span><strong>{status.private_apps_url?"configured":status.private_apps_enabled?"pending / unavailable":"disabled"}</strong></div>
      <button className="text-button" disabled={busy||status.request_pending} onClick={()=>setAction(status.private_apps_enabled?"disable_private_apps":"enable_private_apps")}>{status.private_apps_enabled?"Disable":"Enable"} private HTTPS</button>
      <div className="property"><span>Public HTTPS</span><strong>{status.public_apps_url?"configured":status.public_apps_enabled?"pending / unavailable":"disabled"}</strong></div>
      <button className="text-button" disabled={busy||status.request_pending} onClick={()=>setAction(status.public_apps_enabled?"disable_public_apps":"enable_public_apps")}>{status.public_apps_enabled?"Disable":"Enable"} public HTTPS</button>
      {status.request_pending&&<p className="text-muted">Network change queued.</p>}
      {status.last_result&&<p className="text-muted">Last action: {status.last_result}</p>}
      {action&&<div>
        <p>Confirm {action.replaceAll("_"," ")} for the workstation. Public HTTPS is reachable from the internet; only routes marked public will be forwarded.</p>
        <button className="primary-button" disabled={busy||status.request_pending} onClick={()=>void run(()=>requestHTTPSIngress(action),"Ingress change queued.")}>Confirm network change</button>
        <button className="text-button" onClick={()=>setAction(null)}>Cancel</button>
      </div>}
    </section>}
    {state.kind==="loading"&&<Skeleton/>}
    {state.kind==="error"&&<Notice title="Cannot read routes" role="alert">{state.error.message}</Notice>}
    {state.kind==="ready"&&<>
      <p className="text-muted">{state.data.active?"Project active; upstream checked on each request.":"Project inactive; routes unavailable."}</p>
      <div className="item-group">{state.data.routes.map(row=>{
        const path="/"+state.data.project_slug+"/"+row.route+"/";
        return <div className="item-static" key={row.route}><div className="item-text">
          <strong>{row.route}</strong><small>{row.service}:{row.port} · {row.public?"Public opt-in":"Private only"}</small>
          {state.data.active&&status?.private_apps_url&&<a href={status.private_apps_url+path} target="_blank" rel="noreferrer">Private HTTPS URL</a>}
          {state.data.active&&status?.public_apps_url&&row.public&&<a href={status.public_apps_url+path} target="_blank" rel="noreferrer">Public HTTPS URL</a>}
          <small>{path}</small>
          <button className="text-button" onClick={()=>{setEntry(row);setConfirmed(false);}}>Edit values</button>
          <button className="text-button" onClick={()=>setRemove(row.route)}>Review removal</button>
        </div></div>;
      })}</div>
    </>}
    {remove&&<section className="card"><strong>Remove {remove}?</strong><p>New requests will be rejected; running streams are revoked.</p>
      <button className="primary-button" disabled={busy} onClick={()=>void run(()=>deleteHTTPSRoute(id,remove),"Route removed.")}>Confirm removal</button>
      <button className="text-button" onClick={()=>setRemove(null)}>Cancel</button></section>}
    <div className="section-head">Create / replace route</div>
    <div className="form-stack">
      <label>Route name<input value={entry.route} onChange={e=>change({route:e.target.value})}/></label>
      <label>Compose service<input value={entry.service} onChange={e=>change({service:e.target.value})}/></label>
      <label>Declared TCP port<input type="number" value={entry.port} onChange={e=>change({port:Number(e.target.value)})}/></label>
      <label>Maximum request bytes<input type="number" value={entry.body_limit} onChange={e=>change({body_limit:Number(e.target.value)})}/></label>
      <label>Request deadline (seconds)<input type="number" value={entry.timeout} onChange={e=>change({timeout:Number(e.target.value)})}/></label>
      <label className="confirm-label"><input type="checkbox" checked={entry.public} onChange={e=>change({public:e.target.checked})}/>Allow public internet access to this route</label>
      {entry.public&&<Notice title="Public access">The application must authenticate its own sensitive endpoints. Public applications share the workstation’s public origin; publish only trusted apps.</Notice>}
      <label className="confirm-label"><input type="checkbox" checked={confirmed} disabled={!valid||busy} onChange={e=>setConfirmed(e.target.checked)}/>Confirm route settings</label>
      <button type="button" className="primary-button" disabled={!valid||!confirmed||busy} onClick={()=>void run(()=>putHTTPSRoute(id,entry),"Route saved.")}>Save route</button>
    </div>
    <Feedback error={error} success={success}/><ConfigBack id={id} navigation={navigation}/>
  </ConfigShell>;
}
