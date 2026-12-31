ObjC.import('CoreGraphics'); ObjC.import('Foundation');
// on-screen windows only, owner names and layers; asks for no permission, reads no titles
const list = ObjC.castRefToObject($.CGWindowListCopyWindowInfo(1, 0)); const out = [];
for (let i = 0; i < list.count; i++) { const w = list.objectAtIndex(i); const o = ObjC.unwrap(w.objectForKey('kCGWindowOwnerName')); out.push(o + ':' + ObjC.unwrap(w.objectForKey('kCGWindowLayer'))); }
const bad = out.filter(x => /^(UserNotificationCenter|SecurityAgent|coreautha|CoreServicesUIAgent|universalAccessAuthWarn|loginwindow|ScreenSaverEngine|LocalAuthenticationRemoteService)/.test(x));
(bad.length ? 'DIALOG OR LOCK: ' + bad.join(' ') : 'no system dialog') + ' | windows ' + out.length;
