//! Actual bundled U1 -> Rust command -> coordinator -> native store fixture.
//! All transports and credential storage are explicit test-owned dependencies.
use async_trait::async_trait;
use avibe_desktop_lib::instance_client::{self, NativeClientConfig};
use avibe_runtime_host::{
    instance_client::{
        account::Passkeys,
        protocol::*,
        storage::{ConnectionStore, Credentials},
        transport::{Epoch, Request, Response, Transport},
    },
    LoopbackOrigin,
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    io::BufRead,
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering},
        Arc, Mutex,
    },
};
use tauri::{Listener, Manager, WebviewUrl, WebviewWindowBuilder};
use tokio::sync::oneshot;
use url::Url;

#[derive(Deserialize)]
struct Config {
    root: PathBuf,
    backend: Url,
    provider: Url,
    local: Url,
    proxy: Url,
    mappings: PathBuf,
}
struct Wire {
    client: reqwest::Client,
    config: Arc<Config>,
    controls: Arc<Controls>,
}
#[derive(Default)]
struct Controls {
    hold: Mutex<Option<(String, oneshot::Receiver<()>)>>,
    release: Mutex<Option<oneshot::Sender<()>>>,
    bad_csrf: AtomicBool,
}
struct Lifecycle {
    remaining: AtomicUsize,
    coordinator: Arc<avibe_runtime_host::instance_client::coordinator::Coordinator>,
    local_origin: Arc<Mutex<Option<LoopbackOrigin>>>,
    local: LoopbackOrigin,
}
impl Lifecycle {
    fn take_interrupt(&self) -> bool {
        let mut remaining = self.remaining.load(Ordering::SeqCst);
        while let Some(next) = remaining.checked_sub(1) {
            match self
                .remaining
                .compare_exchange(remaining, next, Ordering::SeqCst, Ordering::SeqCst)
            {
                Ok(_) => return true,
                Err(current) => remaining = current,
            }
        }
        false
    }

    fn change(&self, origin: Option<LoopbackOrigin>) {
        *self.local_origin.lock().unwrap() = origin.clone();
        self.coordinator.local_origin(origin);
    }
}
#[async_trait]
impl Transport for Wire {
    async fn send(&self, request: Request) -> Result<Response, ClientError> {
        let target = match request.url.host_str() {
            Some("avibe.bot") => self.config.backend.clone(),
            Some("provider.fixture.test") => self.config.provider.clone(),
            _ if request.url.origin() == self.config.local.origin() => self.config.local.clone(),
            Some(host) => {
                let mappings: HashMap<String, Url> = serde_json::from_slice(
                    &std::fs::read(&self.config.mappings).map_err(|_| ClientError::new("fixture_mapping_missing"))?,
                )
                .map_err(|_| ClientError::new("fixture_mapping_invalid"))?;
                mappings
                    .get(host)
                    .cloned()
                    .ok_or_else(|| ClientError::new("fixture_egress_denied"))?
            }
            _ => return Err(ClientError::new("fixture_egress_denied")),
        };
        assert_eq!(target.scheme(), "http");
        assert_eq!(target.host_str(), Some("127.0.0.1"));
        let mut url = target;
        url.set_path(request.url.path());
        url.set_query(request.url.query());
        let mut headers = request.headers;
        headers.insert(
            "Host",
            request.url[url::Position::BeforeHost..url::Position::AfterPort]
                .parse()
                .unwrap(),
        );
        headers.insert("X-Fixture-Scheme", request.url.scheme().parse().unwrap());
        if request.url.path() == "/api/desktop/local-instance/prepare"
            && self.controls.bad_csrf.swap(false, Ordering::SeqCst)
        {
            headers.insert("X-Vibe-CSRF-Token", "fixture-wrong-token".parse().unwrap());
        }
        let mut call = self.client.request(request.method, url).headers(headers);
        if let Some(body) = request.body {
            call = call.json(&body);
        }
        let response = call.send().await?;
        let result = Response {
            status: response.status().as_u16(),
            headers: response.headers().clone(),
            body: response.bytes().await?.to_vec(),
        };
        let held = {
            let mut hold = self.controls.hold.lock().unwrap();
            if hold.as_ref().is_some_and(|(path, _)| path == request.url.path()) {
                hold.take().map(|(_, receiver)| receiver)
            } else {
                None
            }
        };
        if let Some(receiver) = held {
            emit(json!({"event":"http_held","path":request.url.path(),"status":result.status}));
            tokio::time::timeout(std::time::Duration::from_secs(30), receiver)
                .await
                .map_err(|_| ClientError::new("fixture_hold_timeout"))?
                .map_err(|_| ClientError::new("fixture_hold_cancelled"))?;
        }
        Ok(result)
    }
}
#[derive(Default)]
struct Private(Mutex<HashMap<String, Vec<u8>>>, AtomicBool, AtomicUsize, AtomicBool);
impl Credentials for Private {
    fn read(&self, id: &str) -> Result<Option<Vec<u8>>, ClientError> {
        Ok(self.0.lock().unwrap().get(id).cloned())
    }
    fn write(&self, id: &str, bytes: &[u8]) -> Result<(), ClientError> {
        if self.3.swap(false, Ordering::SeqCst) {
            return Err(ClientError::new("credentials_unavailable"));
        }
        self.0.lock().unwrap().insert(id.into(), bytes.into());
        Ok(())
    }
    fn erase(&self, id: &str) -> Result<(), ClientError> {
        self.2.fetch_add(1, Ordering::SeqCst);
        if self.1.load(Ordering::SeqCst) {
            return Err(ClientError::new("credentials_unavailable"));
        }
        self.0.lock().unwrap().remove(id);
        Ok(())
    }
}
struct NoSystemPasskey;
#[async_trait]
impl Passkeys for NoSystemPasskey {
    async fn assert(&self, _: Value, _: Epoch) -> Result<Value, ClientError> {
        Err(ClientError::new("fixture_passkey_unavailable"))
    }
}
fn emit(value: Value) {
    println!("{value}");
}
#[tauri::command]
async fn desktop_client_request(
    window: tauri::Webview,
    app: tauri::AppHandle,
    request: ClientRequest,
) -> Result<ClientReply, String> {
    let reply = instance_client::desktop_client_request(window, app, request).await;
    emit(json!({"event":"reply","error":match &reply {
        Ok(reply) => reply.error.as_ref().map(|error|error.code.as_str()),
        Err(error) => Some(error.as_str()),
    }}));
    reply
}

fn main() {
    let config: Config =
        serde_json::from_slice(&std::fs::read(std::env::args().nth(1).expect("fixture config")).unwrap()).unwrap();
    let home = PathBuf::from(std::env::var_os("HOME").unwrap());
    assert!(home.starts_with(&config.root));
    assert_eq!(config.proxy.host_str(), Some("127.0.0.1"));
    let config = Arc::new(config);
    let mut context = tauri::generate_context!();
    context.config_mut().build.dev_url = None;
    context.config_mut().app.windows[0].proxy_url = Some(config.proxy.clone());
    let setup = config.clone();
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .invoke_handler(tauri::generate_handler![desktop_client_request])
        .plugin(tauri::plugin::Builder::<_,()>::new("instance-fixture")
            .on_webview_ready(|_view| {
                #[cfg(target_os="macos")]
                {
                    support::fixture_tls::install(&_view);
                    support::fixture_event::install(&_view);
                }
                if let Some(lifecycle) = _view.app_handle().try_state::<Lifecycle>() {
                    if lifecycle.take_interrupt() {
                        let next = lifecycle.local_origin.lock().unwrap().is_none().then(|| lifecycle.local.clone());
                        lifecycle.change(next);
                        emit(json!({"event":"window_lifecycle_interrupted","remaining":lifecycle.remaining.load(Ordering::SeqCst)}));
                    }
                }
            })
            .on_page_load(|view, payload| {
                emit(json!({"event":"page_load","label":view.label(),"finished":payload.event()==tauri::webview::PageLoadEvent::Finished,"origin":payload.url().origin().ascii_serialization(),"path":payload.url().path()}));
                if view.window().label()=="main" && payload.event()==tauri::webview::PageLoadEvent::Finished {
                    instance_client::page_loaded(view.app_handle());
                    emit(json!({"event":"loaded","url":payload.url().as_str()}));
                }
            })
            .on_navigation(|view, url| {
                if url.scheme()=="fixture-result" {
                    let data = url.query_pairs().find(|(key,_)|key=="value").map(|(_,value)|value.into_owned()).unwrap_or_default();
                    emit(json!({"event":"javascript","value":serde_json::from_str::<Value>(&data).unwrap_or(Value::String(data))}));
                    return false;
                }
                if instance_client::presentation_request(view.app_handle(),view.label(),||view.url().ok(),url) {
                    return false;
                }
                let allowed=instance_client::navigation(view.app_handle(),view.label(),url).unwrap_or_else(|| {
                    url.scheme()=="tauri" || url.host_str()==Some("127.0.0.1")
                });
                emit(json!({"event":"navigation","origin":url.origin().ascii_serialization(),"path":url.path(),"allowed":allowed}));
                allowed
            }).build())
        .setup(move |app| {
            assert!(app.path().app_local_data_dir()?.starts_with(&setup.root));
            assert!(app.path().app_data_dir()?.starts_with(&setup.root));
            avibe_desktop_lib::updater::init(app.handle())?;
            app.listen_any(avibe_desktop_lib::updater::STATE_EVENT, |event| {
                emit(json!({"event":"update","state":serde_json::from_str::<Value>(event.payload()).unwrap()}));
            });
            let bundle:Url="tauri://localhost/".parse()?;
            let asset=app.asset_resolver().get("account/index.html".into()).expect("U1 bundle missing");
            assert!(std::str::from_utf8(asset.bytes()).unwrap().contains("avibe-desktop-client-version"));
            let store=ConnectionStore::new(setup.root.join("connection.json"));
            let record=store.load("小明的 Mac").map_err(|error|std::io::Error::other(error.code))?;
            let private=Arc::new(Private::default());
            let controls=Arc::new(Controls::default());
            let local=LoopbackOrigin::parse(setup.local.as_str())?;
            let local_origin=Arc::new(Mutex::new(Some(local.clone())));
            let coordinator=instance_client::attach(app.handle(),NativeClientConfig {
                bundle:bundle.clone(), state:ClientState::new("小明的 Mac".into(),"0.1.0".into(),json!({"phase":"idle","channel":"stable","prereleases":false,"interactive":false})),
                record,store,local_origin:local_origin.clone(),
            },Arc::new(Wire { client:reqwest::Client::builder().no_proxy().redirect(reqwest::redirect::Policy::none()).build()?,config:setup.clone(),controls:controls.clone() }),private.clone(),Arc::new(NoSystemPasskey));
            coordinator.local_origin(Some(local.clone()));
            app.manage(Lifecycle{remaining:AtomicUsize::new(0), coordinator:coordinator.clone(),
                local_origin:local_origin.clone(),local});
            let mut window_config=app.config().app.windows[0].clone();
            window_config.url=WebviewUrl::External(bundle);
            let document_window=instance_client::window_created(app.handle()).unwrap();
            WebviewWindowBuilder::from_config(app,&window_config)?
                .on_page_load(move |view,payload| {
                    if payload.event()==tauri::webview::PageLoadEvent::Started {
                        instance_client::document_started(view.app_handle(),document_window,payload.url());
                    }
                })
                .initialization_script(instance_client::initial_script(app.handle()).unwrap())
                .visible(false).build()?;
            instance_client::present(app.handle(),"account");
            let handle=app.handle().clone();
            std::thread::spawn(move || {
                for line in std::io::stdin().lock().lines() {
                    let command:Value=serde_json::from_str(&line.unwrap()).unwrap();
                    match command["action"].as_str().unwrap() {
                        "credential_write_failure"=> {
                            private.3.store(true, Ordering::SeqCst);
                            emit(json!({"event":"control_ready"}));
                        },
                        "credential_failure"=> {
                            private.1.store(command["enabled"].as_bool().unwrap(), Ordering::SeqCst);
                            emit(json!({"event":"control_ready"}));
                        },
                        "state"=>emit(json!({"event":"state","state":coordinator.state(),"credential_count":private.0.lock().unwrap().len(),
                            "erase_calls": private.2.load(Ordering::SeqCst),
                            "instance_stores": std::fs::read_dir(handle.path().app_local_data_dir().unwrap().join("instance-stores")).map(|entries|entries.count()).unwrap_or(0),
                            "visible":handle.get_window("main").is_some_and(|window|window.is_visible().unwrap_or(false)),
                            "views":handle.webviews().into_values().map(|view|json!({"label":view.label(),"physical":view.window().label()})).collect::<Vec<_>>(),
                        })),
                        "wrong_csrf"=> { controls.bad_csrf.store(true, Ordering::SeqCst);emit(json!({"event":"control_ready"})); },
                        "hold"=> {
                            let (sender,receiver)=oneshot::channel();
                            *controls.hold.lock().unwrap()=Some((command["path"].as_str().unwrap().into(),receiver));
                            *controls.release.lock().unwrap()=Some(sender);
                            emit(json!({"event":"control_ready"}));
                        },
                        "release"=> { controls.release.lock().unwrap().take().unwrap().send(()).unwrap(); },
                        #[cfg(target_os="macos")]
                        "dialog"=> {
                            let choice=command["choice"].as_u64().map(|value|value as usize);
                            handle.run_on_main_thread(move || emit(support::fixture_dialog::inspect(choice))).unwrap();
                        },
                        #[cfg(target_os="macos")]
                        "hold_account_event"=> {
                            let coordinator=coordinator.clone();
                            handle.run_on_main_thread(move || {
                                support::fixture_event::arm();
                                coordinator.desktop_update(json!({"phase":"idle","channel":"stable","prereleases":false,"interactive":false}));
                            }).unwrap();
                        },
                        #[cfg(target_os="macos")]
                        "release_account_event"=> {
                            handle.run_on_main_thread(support::fixture_event::release).unwrap();
                        },
                        "escape"=> {
                            let coordinator=coordinator.clone();
                            tauri::async_runtime::spawn(async move {
                                let reply=coordinator.request(ClientRequest{version:1,request_id:"fixture-local-escape".into(),
                                    expected_generation:coordinator.state().generation,action:ClientAction::ReturnLocal}).await;
                                emit(json!({"event":"escaped","ok":reply.ok}));
                            });
                        },
                        "local_unavailable"=> {
                            coordinator.local_origin(None);
                            emit(json!({"event":"local_unavailable","generation":coordinator.state().generation}));
                        },
                        "runtime_offline"=> {
                            *local_origin.lock().unwrap()=None;
                            coordinator.local_origin(None);
                            emit(json!({"event":"runtime_offline"}));
                        },
                        "runtime_rebind"=> {
                            let lifecycle=handle.state::<Lifecycle>();
                            lifecycle.change(Some(lifecycle.local.clone()));
                            emit(json!({"event":"runtime_rebind"}));
                        },
                        "interrupt_windows"=> {
                            handle.state::<Lifecycle>().remaining.store(command["count"].as_u64().unwrap() as usize,Ordering::SeqCst);
                            emit(json!({"event":"control_ready"}));
                        },
                        "presentation_status"=> {
                            let view=instance_client::active_webview(&handle);
                            let url=view.as_ref().and_then(|view|view.url().ok());
                            emit(json!({"event":"presentation_status","url":url,
                                "label":view.as_ref().map(|view|view.label()),
                                "allowed":view.as_ref().zip(url.as_ref()).is_some_and(|(view,url)|instance_client::caller_can_present(&handle,view.label(),url))}));
                        },
                        "remote_update"=> {
                            let path=handle.path().app_data_dir().unwrap().join(avibe_runtime_host::update_status::DESKTOP_UPDATE_REQUEST_FILE);
                            assert!(path.starts_with(&setup.root));
                            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
                            std::fs::write(path,serde_json::to_vec(&command["request"]).unwrap()).unwrap();
                            avibe_desktop_lib::updater::handle_remote_update_request(&handle);
                            emit(json!({"event":"remote_dispatched"}));
                        },
                        "eval"=> match command["label"].as_str().and_then(|label|handle.get_webview(label)).or_else(||instance_client::active_webview(&handle)) {
                            Some(window) => window.eval(command["script"].as_str().unwrap()).unwrap(),
                            // Between two documents there is nobody to ask; the test asks again.
                            None => emit(json!({"event":"eval_without_view"})),
                        },
                        "present"=> { instance_client::present(&handle, match command["view"].as_str().unwrap() {
                            "instances"=>"instances","sign-out"=>"sign-out","account"=>"account","updates"=>"updates",_=>panic!("unsupported view"),
                        }); },
                        "exit"=> {handle.exit(0);break;},
                        _=>panic!("unsupported fixture command"),
                    }
                }
            });
            emit(json!({"event":"native_ready"}));
            Ok(())
        }).build(context).unwrap();
    app.run(|app, event| {
        if let tauri::RunEvent::ExitRequested { api, code, .. } = event {
            let replacement = instance_client::replacing_window_exit(app, code);
            emit(json!({"event":"exit_requested","code":code,"replacement":replacement}));
            if replacement {
                api.prevent_exit();
            }
        }
    });
}
mod support {
    #[cfg(target_os = "macos")]
    pub mod fixture_dialog;
    #[cfg(target_os = "macos")]
    pub mod fixture_event;
    #[cfg(target_os = "macos")]
    pub mod fixture_tls;
}
