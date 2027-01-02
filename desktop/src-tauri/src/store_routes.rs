//! Which hosts a WKWebView's data store reaches through a listener of this
//! app, and through which one.
//!
//! WebKit takes the whole list at once (`proxyConfigurations`), so whoever
//! sets one route also decides about every other. All routes are therefore
//! written here: the one route that is for good ([`keep`]) stays in the list
//! whatever the direct path to an instance sets or takes away ([`set`]).
//! Everything runs on the main thread, as WebKit requires.

use std::{
    cell::RefCell,
    ffi::{c_char, c_void, CStr, CString},
    net::SocketAddrV4,
};

use objc2::{
    msg_send,
    rc::Retained,
    runtime::{NSObject, NSObjectProtocol},
    sel, MainThreadMarker,
};
use objc2_foundation::NSArray;
use objc2_web_kit::WKWebView;

/// Connections to `host`, and the hosts below it, go to the CONNECT listener
/// at `listener`.
pub struct Route<'a> {
    pub host: &'a str,
    pub listener: SocketAddrV4,
    /// The user name and password the listener asks for, if it does.
    pub login: Option<(&'a str, &'a str)>,
    /// Whether the store may go to the host's own address when the listener
    /// cannot be reached or refuses. With `false` such a request fails.
    pub failover: bool,
}

thread_local! {
    /// The route that is for good, made once for every store it is kept on.
    static KEPT: RefCell<Option<Retained<NSObject>>> = const { RefCell::new(None) };
}

/// Puts `route` into the list of `webview`'s data store for good, beside what
/// the list holds. There is one such route in the app: the first call makes
/// it, a later one puts the same into another store. `false` when the system
/// cannot (before macOS 14) or refuses; nothing is then changed.
pub fn keep(webview: &WKWebView, _mtm: MainThreadMarker, route: &Route) -> bool {
    let Some(mut list) = read(webview) else { return false };
    let Some(config) = KEPT.with_borrow_mut(|kept| {
        if kept.is_none() {
            *kept = configuration(route);
        }
        kept.clone()
    }) else {
        return false;
    };
    if list.contains(&config) {
        return true;
    }
    list.push(config);
    write(webview, &list)
}

/// Replaces every other route: with `route`, or with none.
/// `false` as for [`keep`].
pub fn set(webview: &WKWebView, _mtm: MainThreadMarker, route: Option<&Route>) -> bool {
    let mut list = Vec::new();
    if let Some(route) = route {
        let Some(config) = configuration(route) else {
            return false;
        };
        list.push(config);
    }
    let Some(now) = read(webview) else { return false };
    // Only if this store holds it: it is kept on the stores it was put into.
    KEPT.with_borrow(|kept| list.extend(now.into_iter().filter(|held| kept.as_ref() == Some(held))));
    write(webview, &list)
}

fn read(webview: &WKWebView) -> Option<Vec<Retained<NSObject>>> {
    // SAFETY: Main thread. `proxyConfigurations` is an array of
    // `nw_proxy_config_t`, which are Objective-C objects, or nil; it is asked
    // only of a store that has it (macOS 14).
    unsafe {
        let store = webview.configuration().websiteDataStore();
        if !store.respondsToSelector(sel!(setProxyConfigurations:)) {
            return None;
        }
        let list: Option<Retained<NSArray<NSObject>>> = msg_send![&*store, proxyConfigurations];
        Some(list.map(|list| list.to_vec()).unwrap_or_default())
    }
}

fn write(webview: &WKWebView, list: &[Retained<NSObject>]) -> bool {
    // SAFETY: As in `read`.
    unsafe {
        let store = webview.configuration().websiteDataStore();
        if !store.respondsToSelector(sel!(setProxyConfigurations:)) {
            return false;
        }
        let list = NSArray::from_retained_slice(list);
        let _: () = msg_send![&*store, setProxyConfigurations: &*list];
    }
    true
}

fn configuration(route: &Route) -> Option<Retained<NSObject>> {
    let network = Network::load()?;
    let host = CString::new(route.host).ok()?;
    let address = CString::new(route.listener.ip().to_string()).ok()?;
    let port = CString::new(route.listener.port().to_string()).ok()?;
    let login = match route.login {
        Some((username, password)) => Some((CString::new(username).ok()?, CString::new(password).ok()?)),
        None => None,
    };
    // SAFETY: The functions were found in this process under their own
    // names and have the signatures of <Network/proxy_config.h>; every
    // string is NUL-terminated and outlives its call; each object returned
    // is owned here and released when its `Retained` is dropped.
    unsafe {
        let endpoint = Retained::from_raw((network.endpoint_create_host)(address.as_ptr(), port.as_ptr()))?;
        let config = Retained::from_raw((network.create_http_connect)(
            Retained::as_ptr(&endpoint).cast_mut(),
            std::ptr::null_mut(),
        ))?;
        let raw = Retained::as_ptr(&config).cast_mut();
        (network.add_match_domain)(raw, host.as_ptr());
        if let Some((username, password)) = &login {
            (network.set_username_and_password)(raw, username.as_ptr(), password.as_ptr());
        }
        (network.set_failover_allowed)(raw, route.failover);
        Some(config)
    }
}

type EndpointCreateHost = unsafe extern "C" fn(*const c_char, *const c_char) -> *mut NSObject;
type CreateHttpConnect = unsafe extern "C" fn(*mut NSObject, *mut NSObject) -> *mut NSObject;
type AddMatchDomain = unsafe extern "C" fn(*mut NSObject, *const c_char);
type SetUsernameAndPassword = unsafe extern "C" fn(*mut NSObject, *const c_char, *const c_char);
type SetFailoverAllowed = unsafe extern "C" fn(*mut NSObject, bool);

/// The proxy-configuration functions of Network.framework, which exist from
/// macOS 14. They are looked up by name when a route is installed, so the
/// shell still starts on a system without them.
struct Network {
    endpoint_create_host: EndpointCreateHost,
    create_http_connect: CreateHttpConnect,
    add_match_domain: AddMatchDomain,
    set_username_and_password: SetUsernameAndPassword,
    set_failover_allowed: SetFailoverAllowed,
}

impl Network {
    fn load() -> Option<Self> {
        let endpoint_create_host = symbol(c"nw_endpoint_create_host")?;
        let create_http_connect = symbol(c"nw_proxy_config_create_http_connect")?;
        let add_match_domain = symbol(c"nw_proxy_config_add_match_domain")?;
        let set_username_and_password = symbol(c"nw_proxy_config_set_username_and_password")?;
        let set_failover_allowed = symbol(c"nw_proxy_config_set_failover_allowed")?;
        // SAFETY: Each symbol is the C function of that name in
        // <Network/endpoint.h> or <Network/proxy_config.h>, whose signature
        // is the type it is given here.
        unsafe {
            Some(Self {
                endpoint_create_host: std::mem::transmute::<*mut c_void, EndpointCreateHost>(endpoint_create_host),
                create_http_connect: std::mem::transmute::<*mut c_void, CreateHttpConnect>(create_http_connect),
                add_match_domain: std::mem::transmute::<*mut c_void, AddMatchDomain>(add_match_domain),
                set_username_and_password: std::mem::transmute::<*mut c_void, SetUsernameAndPassword>(
                    set_username_and_password,
                ),
                set_failover_allowed: std::mem::transmute::<*mut c_void, SetFailoverAllowed>(set_failover_allowed),
            })
        }
    }
}

fn symbol(name: &CStr) -> Option<*mut c_void> {
    extern "C" {
        fn dlsym(handle: *mut c_void, symbol: *const c_char) -> *mut c_void;
    }
    // `RTLD_DEFAULT`, from <dlfcn.h>: every image loaded in this process.
    // WebKit links Network.framework, so a process with a WKWebView has it.
    let default_handle = -2isize as *mut c_void;
    // SAFETY: `name` is NUL-terminated; a missing symbol is a null pointer.
    let found = unsafe { dlsym(default_handle, name.as_ptr()) };
    (!found.is_null()).then_some(found)
}
