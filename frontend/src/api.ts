import {UserManager, WebStorageStateStore} from 'oidc-client-ts'
import type {AuthSession, Identity} from './types'

type AuthConfig={authority:string;client_id:string;scope:string}
let managerPromise:Promise<UserManager>|null=null
let sessionPromise:Promise<AuthSession>|null=null

async function manager(){
  if(!managerPromise){
    managerPromise=fetch('/api/v1/auth/config').then(async response=>{
      if(!response.ok)throw new Error('无法读取企业登录配置')
      const config=await response.json() as AuthConfig
      return new UserManager({...config,redirect_uri:`${window.location.origin}/`,post_logout_redirect_uri:`${window.location.origin}/`,response_type:'code',userStore:new WebStorageStateStore({store:window.sessionStorage}),monitorSession:true})
    })
  }
  return managerPromise
}
async function loadSession():Promise<AuthSession>{
  const userManager=await manager()
  const query=new URLSearchParams(window.location.search)
  if(query.has('code')&&query.has('state')){
    await userManager.signinRedirectCallback()
    window.history.replaceState({},document.title,window.location.pathname)
  }
  const user=await userManager.getUser()
  if(!user||user.expired){
    await userManager.signinRedirect({state:{returnUrl:window.location.pathname}})
    return new Promise<AuthSession>(()=>undefined)
  }
  const response=await fetch('/api/v1/auth/me',{headers:{Authorization:`Bearer ${user.access_token}`}})
  if(!response.ok){await userManager.removeUser();throw new Error('企业身份校验失败，请重新登录')}
  return{access_token:user.access_token,identity:await response.json() as Identity}
}

export async function ensureSession():Promise<AuthSession>{sessionPromise??=loadSession().catch(error=>{sessionPromise=null;throw error});return sessionPromise}
export async function logout(){const userManager=await manager();sessionPromise=null;await userManager.signoutRedirect()}

export async function api(path:string,init:RequestInit={},retry=true):Promise<Response>{
  const session=await ensureSession()
  const headers=new Headers(init.headers)
  headers.set('Authorization',`Bearer ${session.access_token}`)
  const response=await fetch(path,{...init,headers})
  if(response.status===401&&retry){sessionPromise=null;await(await manager()).removeUser();return api(path,init,false)}
  if(!response.ok){const body=await response.json().catch(()=>null);throw new Error(body?.detail?.code??body?.detail??`HTTP ${response.status}`)}
  return response
}
