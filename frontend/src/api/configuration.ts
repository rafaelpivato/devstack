import { apiRequest } from "./client";
import { isProjectId } from "../navigation/routes";
import { resolveApplicationUrl } from "../lib/applicationUrls";

const project=(id:string)=>{if(!isProjectId(id))throw Error("Invalid project ID");return "/api/v2/projects/"+id;};
export interface ComposeDocument {content:string;revision:string}
export interface ApplicationDefinition {name:string;url?:string;service?:string;port?:number|null}
export interface TaskDefinition {name:string;service:string;mode:string;image:string;network:string;command:string[]}
export interface SettingsCollection {applications:ApplicationDefinition[];tasks:TaskDefinition[]}
export interface ReviewedSettings extends SettingsCollection {revision:string}
export interface WebhookRoute {route:string;service:string;port:number;destination:string}
export interface WebhookList {webhooks:WebhookRoute[]}
export interface GitHubIdentity {public_key:string|null}
export interface GitHubTestResult {authenticated_user:string}
export interface ReleaseStatus {
  installed:string;latest:string|null;update_available:boolean;
  update:{phase:string;unit_state:string;last_result:string;last_exit_code:string}|null;
  check_error:string|null;
}
export const readCompose=(id:string,signal?:AbortSignal)=>
  apiRequest<ComposeDocument>(project(id)+"/compose",{signal});
export const saveCompose=(id:string,content:string,revision:string)=>
  apiRequest<ComposeDocument>(project(id)+"/compose",{method:"PUT",body:{content,revision}});
export const readReviewedSettings=(id:string,signal?:AbortSignal)=>
  apiRequest<ReviewedSettings>(project(id)+"/settings-review",{signal});
export const saveReviewedSettings=(id:string,data:ReviewedSettings)=>
  apiRequest<SettingsCollection>(project(id)+"/settings-review",{method:"PUT",body:data});
export const readWebhooks=(id:string,signal?:AbortSignal)=>
  apiRequest<WebhookList>(project(id)+"/webhooks",{signal});
export const putWebhook=(id:string,route:string,service:string,port:number,destination:string)=>
  apiRequest<WebhookRoute>(project(id)+"/webhooks/"+encodeURIComponent(route),
    {method:"PUT",body:{service,port,destination}});
export const deleteWebhook=(id:string,route:string)=>
  apiRequest<{removed:boolean}>(project(id)+"/webhooks/"+encodeURIComponent(route),{method:"DELETE"});
export const renameProject=(id:string,name:string)=>
  apiRequest<{project:{id:string;name:string;slug:string}}>(project(id),
    {method:"PATCH",body:{name}});
export const readGitHubIdentity=(signal?:AbortSignal)=>
  apiRequest<GitHubIdentity>("/api/v2/github/ssh",{signal});
export const createGitHubIdentity=()=>
  apiRequest<GitHubIdentity>("/api/v2/github/ssh/generate",{method:"POST"});
export const testGitHubIdentity=()=>
  apiRequest<GitHubTestResult>("/api/v2/github/ssh/test",{method:"POST"});
export const readReleaseStatus=(check:boolean,signal?:AbortSignal)=>
  apiRequest<ReleaseStatus>("/api/v2/devstack/update-status"+(check?"?check=1":""),{signal});
export const startReleaseUpdate=()=>
  apiRequest<{message:string}>("/api/v2/devstack/update-now",{method:"POST",body:{}});
/** Strict contract before sending a collection-wide replacement. */
export function validateCollection(value:unknown):value is SettingsCollection {
  if(!value || typeof value!=="object" || Array.isArray(value))return false;
  const row=value as Record<string,unknown>;
  if(Object.keys(row).sort().join(",")!=="applications,tasks" ||
     !Array.isArray(row.applications) || !Array.isArray(row.tasks) ||
     row.applications.length>30 || row.tasks.length>40) return false;
  const apps=row.applications.every((a:unknown)=>{
    if(!a||typeof a!=="object"||Array.isArray(a))return false;
    const obj=a as Record<string,unknown>;
    if(typeof obj.name!=="string")return false;
    if(Object.keys(obj).sort().join(",")==="name,url")
      return typeof obj.url==="string" && resolveApplicationUrl(obj.url,"devstack.example")!==null;
    return Object.keys(obj).every(k=>["name","service","port"].includes(k)) &&
      typeof obj.service==="string" &&
      (obj.port===undefined||(Number.isInteger(obj.port)&&Number(obj.port)>0&&Number(obj.port)<=65535));
  });
  const tasks=row.tasks.every((t:unknown)=>{
    if(!t||typeof t!=="object"||Array.isArray(t))return false;
    const obj=t as Record<string,unknown>;
    return Object.keys(obj).every(k=>["name","service","mode","image","network","command"].includes(k)) &&
      ["name","service","mode","image","network"].every(k=>typeof obj[k]==="string") &&
      Array.isArray(obj.command) && obj.command.every((c:unknown)=>typeof c==="string");
  });
  return apps&&tasks;
}

export interface NetworkPreflight {
  health:"ready"|"disabled"|"attention"|"unknown";
  tailscale:"connected"|"disconnected"|"unknown";
  identity:"verified"|"not_configured"|"changed"|"unknown";
  private_dashboard:"ready"|"migration_required"|"missing"|"unknown";
  public_funnel:"configured"|"disabled"|"pending"|"unknown";
  gateway:"ready"|"unavailable"|"not_checked";
  external_reachability:"not_tested";
  reason?:"none"|"snapshot_unavailable"|"tailscale_status_unavailable"|"tailscale_disconnected"|
    "identity_invalid"|"identity_not_configured"|"identity_changed"|"identity_unavailable"|
    "serve_status_unavailable"|"routes_unrecognized"|"preferences_unavailable"|
    "private_route_migration"|"public_route_pending"|"gateway_unavailable";
}
export interface MCPStatus {
  gateway:"running"|"stopped";funnel:"enabled"|"disabled"|"unknown";
  url:string|null; private_url?:string|null; network_phase?:string; migration_required?:boolean; legacy_webhooks_active?:boolean; webhooks_enabled?:boolean;
  private_apps_enabled?:boolean; public_apps_enabled?:boolean; private_apps_url?:string|null; public_apps_url?:string|null;
  request_pending:boolean; request_state:string; last_result:string|null; installed:boolean;
  network_preflight?:NetworkPreflight;
}
export const readMCPStatus=(signal?:AbortSignal)=>
  apiRequest<MCPStatus>("/api/v2/devstack/mcp",{signal});
export const requestMCPAction=(action:"enable"|"disable"|"disable_webhooks"|"enable_webhooks")=>
  apiRequest<{message:string;request_pending:true}>("/api/v2/devstack/mcp/"+action,{method:"POST",body:{}});

export interface MCPAuthorizationRequest {
  id:string; client:string; created_at:string; scope:string;
}
export interface MCPConnection {
  id:string;name:string;created_at:string;scope:string;
}
export const readMCPConnections=()=>
  apiRequest<{connections:MCPConnection[]}>("/api/v2/devstack/mcp/connections");
export const readMCPApproval=(id:string)=>
  apiRequest<{request:MCPAuthorizationRequest}>("/api/v2/devstack/mcp/auth-requests/"+encodeURIComponent(id));
export const decideMCPApproval=(id:string,action:"approve"|"deny")=>
  apiRequest<{redirect:string}>("/api/v2/devstack/mcp/auth-requests/"+
    encodeURIComponent(id)+"/"+action,{method:"POST",body:{}});
export const revokeMCPConnection=(id:string)=>
  apiRequest<{revoked:boolean}>("/api/v2/devstack/mcp/connections/"+encodeURIComponent(id),{method:"DELETE"});

export interface HTTPSRoute {
  route:string; service:string; port:number; public:boolean; body_limit:number; timeout:number;
}
export const readHTTPSRoutes=(id:string,signal?:AbortSignal)=>
  apiRequest<{active:boolean;project_slug:string;routes:HTTPSRoute[]}>(project(id)+"/https-routes",{signal});
export const putHTTPSRoute=(id:string,row:HTTPSRoute)=>{
  const {route,...body}=row;
  return apiRequest<HTTPSRoute>(project(id)+"/https-routes/"+encodeURIComponent(route),{method:"PUT",body});
};
export const deleteHTTPSRoute=(id:string,route:string)=>
  apiRequest<{removed:boolean}>(project(id)+"/https-routes/"+encodeURIComponent(route),{method:"DELETE"});
export const requestHTTPSIngress=(action:"enable_private_apps"|"disable_private_apps"|"enable_public_apps"|"disable_public_apps")=>
  apiRequest<{message:string;request_pending:true}>("/api/v2/devstack/mcp/"+action,{method:"POST",body:{}});
