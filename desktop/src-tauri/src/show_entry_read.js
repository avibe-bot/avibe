// Runs in WebKit's isolated world with a native-selected origin and Session.
// No page-supplied URL, title, icon bytes, destination or instance is accepted.
if (location.origin !== origin) return null;
const read = async (path) => {
  const response = await fetch(path, {credentials:'same-origin', cache:'no-store', redirect:'error'});
  if (!response.ok || new URL(response.url).origin !== origin) throw new Error('access');
  return response.json();
};
const path = '/api/show-pages/' + encodeURIComponent(sessionID);
const access = await read(path + '/access');
if (access.can_use !== true) return null;
const page = await read(path);
if (page.session_id !== sessionID || page.offline === true
    || !['private', 'limited', 'public'].includes(page.visibility)) return null;
// Preserve a recipient's share admission; an owner keeps the author route.
const route = access.can_manage === true || page.visibility === 'private'
  // The native route grammar uses the server's literal identifier alphabet,
  // including ':'. HTTP fetch paths above remain URL-encoded.
  ? '/show/' + encodeURIComponent(sessionID).replace(/%3A/g, ':') + '/'
  : page.share_id ? '/p/' + encodeURIComponent(page.share_id) + '/' : null;
if (!route) return null;
let icon = null;
if (page.icon_version) {
  const response = await fetch(path + '/icon?v=' + encodeURIComponent(page.icon_version),
    {credentials:'same-origin', cache:'no-store', redirect:'error'});
  if (response.ok && new URL(response.url).origin === origin) {
    const blob = await response.blob();
    if (blob.size <= 2 * 1024 * 1024 && blob.type.startsWith('image/')) {
      const dataURL = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = reject;
        reader.readAsDataURL(blob);
      });
      icon = dataURL.slice(dataURL.indexOf(',') + 1);
    }
  }
}
return {route, instanceId:access.instance_id, shareRoute:page.share_id ? '/p/' + encodeURIComponent(page.share_id) + '/' : null,
  title:page.title || sessionID, icon};
