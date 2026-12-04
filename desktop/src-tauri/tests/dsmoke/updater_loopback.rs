//! Test-only loopback mirror updater check helpers mounted into `src/updater.rs`
//! exclusively inside the ephemeral DSMOKE test assembly. Never compiled into
//! production library or release builds.

use super::*;

pub(crate) fn read_persisted_status(app: &AppHandle) -> Result<Option<UpdateStatusRecord>, String> {
    app.state::<Updater>().status.read().map_err(|error| error.to_string())
}

pub(crate) fn check_against_loopback_mirror(
    app: AppHandle,
    index_url: &url::Url,
    releases_base: &url::Url,
    public_key: String,
) -> Result<(), String> {
    if index_url.scheme() != "http"
        || index_url.host_str() != Some("127.0.0.1")
        || releases_base.scheme() != "http"
        || releases_base.host_str() != Some("127.0.0.1")
    {
        return Err("loopback updater smoke accepts only http://127.0.0.1 URLs".into());
    }
    if public_key.trim().is_empty() || TARGET == "unsupported" {
        return Err("missing public key or unsupported target".into());
    }
    let updater = app.state::<Updater>();
    if updater.busy.swap(true, Ordering::SeqCst) {
        return Err("update_in_progress".into());
    }
    let channel = updater.state.lock().expect("updater state").channel;
    updater.state.lock().expect("updater state").availability_interactive = true;
    set_state(&app, Phase::Checking, None);
    let index_url = index_url.as_str().to_owned();
    let releases_base = releases_base.as_str().trim_end_matches('/').to_owned();
    tauri::async_runtime::spawn(async move {
        let outcome: Result<Option<Manifest>, String> = async {
            let client = reqwest::Client::builder()
                .no_proxy()
                .redirect(reqwest::redirect::Policy::none())
                .connect_timeout(Duration::from_secs(10))
                .read_timeout(Duration::from_secs(30))
                .build()
                .map_err(|_| "HTTP client failed".to_owned())?;
            let index_bytes = fetch(&client, index_url, 8 * 1024 * 1024).await?;
            let releases = update::index_releases(&index_bytes)?;
            let Some((version, release)) = channel.latest_for_target(Discovery::Explicit.candidates(releases), TARGET)
            else {
                return Ok(None);
            };
            set_state(&app, Phase::Checking, Some(version.to_string()));
            if version <= app.package_info().version {
                return Ok(None);
            }
            let name = update::manifest_name(TARGET);
            let signature = format!("{name}.sig");
            if !release.assets.contains(&name) || !release.assets.contains(&signature) {
                return Err("signed updater metadata unavailable; manual installation required".into());
            }
            let raw = fetch(&client, format!("{releases_base}/{}/{name}", release.tag), 64 * 1024).await?;
            let sig = fetch(&client, format!("{releases_base}/{}/{signature}", release.tag), 4096).await?;
            let manifest = Manifest::authenticated(
                &raw,
                std::str::from_utf8(&sig).map_err(|_| "invalid signature")?,
                &public_key,
            )?;
            let commit = release.commit.ok_or("release missing commit")?;
            let artifact = manifest.validate(Channel::of(release.prerelease), &release.tag, &commit, TARGET)?;
            if !release
                .assets
                .iter()
                .any(|asset_name| update::asset_url(&release.tag, asset_name) == artifact.url)
            {
                return Err("updater artifact missing".into());
            }
            Ok(Some(manifest))
        }
        .await;
        match outcome {
            Ok(Some(manifest)) => settle_discovered_update(&app, manifest),
            Ok(None) => {
                set_state(&app, Phase::Current, None);
                publish_check(&app);
                settle_update(&app, None, Settlement::Completed);
            }
            Err(_) => {
                set_state(&app, Phase::Error, None);
                publish_check(&app);
                settle_update(&app, None, Settlement::Failed("check_failed"));
            }
        }
    });
    Ok(())
}
