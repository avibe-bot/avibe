//! Windows x64 driver/helper ownership for the shell lifecycle.
//!
//! A child is born suspended *inside* an unnamed kill-on-close job. Assigning a
//! job after CreateProcess returns would leave an orphan if the shell died in
//! between. PROC_THREAD_ATTRIBUTE_JOB_LIST closes that gap (Windows 10+).
//! No shell elevation, silent breakaway, pipe admission, or resource discovery here.

use std::collections::BTreeMap;
use std::ffi::{OsStr, OsString};
use std::fs::{File, OpenOptions};
use std::io;
use std::mem::{size_of, zeroed};
use std::os::windows::ffi::OsStrExt;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::path::Path;
use std::ptr::{null, null_mut};
use std::time::Duration;

use windows_sys::Win32::Foundation::{SetHandleInformation, HANDLE, HANDLE_FLAG_INHERIT, WAIT_OBJECT_0, WAIT_TIMEOUT};
use windows_sys::Win32::Security::{GetTokenInformation, TokenElevation, TOKEN_ELEVATION, TOKEN_QUERY};
use windows_sys::Win32::System::JobObjects::{
    CreateJobObjectW, IsProcessInJob, JobObjectBasicAccountingInformation, JobObjectBasicProcessIdList,
    JobObjectExtendedLimitInformation, QueryInformationJobObject, SetInformationJobObject, TerminateJobObject,
    JOBOBJECT_BASIC_ACCOUNTING_INFORMATION, JOBOBJECT_BASIC_PROCESS_ID_LIST, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_BREAKAWAY_OK, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};
use windows_sys::Win32::System::Pipes::CreatePipe;
use windows_sys::Win32::System::Threading::{
    CreateProcessW, DeleteProcThreadAttributeList, GetCurrentProcess, InitializeProcThreadAttributeList, OpenProcess,
    OpenProcessToken, ResumeThread, UpdateProcThreadAttribute, WaitForSingleObject, CREATE_NO_WINDOW, CREATE_SUSPENDED,
    CREATE_UNICODE_ENVIRONMENT, EXTENDED_STARTUPINFO_PRESENT, LPPROC_THREAD_ATTRIBUTE_LIST, PROCESS_INFORMATION,
    PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SYNCHRONIZE, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
    PROC_THREAD_ATTRIBUTE_JOB_LIST, STARTF_USESTDHANDLES, STARTUPINFOEXW,
};

const FORCE_STOP_LIMIT: Duration = Duration::from_secs(3);
const POLL_INTERVAL: Duration = Duration::from_millis(20);

#[cfg(test)]
#[path = "windows_process_tests.rs"]
mod tests;

/// The caller supplies its approved executable, arguments, working directory,
/// and complete environment. Nothing is implicitly copied from the shell.
/// Dropping at any point, including before resume or during an async stop,
/// closes the non-inherited job handle and terminates its entire process tree.
#[must_use]
pub(crate) struct OwnedDriver {
    job: OwnedHandle,
    process: OwnedHandle,
    initial_thread: Option<OwnedHandle>,
    stdin: Option<OwnedHandle>,
    pid: u32,
    stop_members: BTreeMap<u32, OwnedHandle>,
    #[cfg(test)]
    stop_failures: u8,
}

impl OwnedDriver {
    pub(crate) fn spawn_suspended(
        executable: &Path,
        args: &[OsString],
        environment: &[(OsString, OsString)],
        directory: &Path,
    ) -> io::Result<Self> {
        require_ordinary_user()?;
        if !executable.is_absolute() || !directory.is_absolute() {
            return Err(invalid("driver executable and working directory must be absolute"));
        }
        let application = wide(executable.as_os_str())?;
        let directory = wide(directory.as_os_str())?;
        let mut command = command_line(executable.as_os_str(), args)?;
        let environment = environment_block(environment)?;
        // SAFETY: the handles created below are unique, unnamed, and not
        // inheritable. Each successful API allocation immediately has an owner.
        let job = unsafe { owned(CreateJobObjectW(null(), null()))? };
        let mut limits: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = unsafe { zeroed() };
        // Helpers inherit the job normally. Only the source driver's explicit
        // CREATE_BREAKAWAY_FROM_JOB target launch escapes; never SILENT_BREAKAWAY.
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK;
        check(unsafe {
            SetInformationJobObject(
                job.as_raw_handle(),
                JobObjectExtendedLimitInformation,
                (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            )
        })?;
        let (stdin_read, stdin_write) = stdin_pipe()?;
        let output: File = OpenOptions::new().write(true).open("NUL")?;
        check(unsafe { SetHandleInformation(output.as_raw_handle(), HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT) })?;
        let jobs = [job.as_raw_handle()];
        let handles = [stdin_read.as_raw_handle(), output.as_raw_handle()];
        // Attribute values outlive the list, as required by Win32. Neither the
        // job handle nor the stdin writer appears in the inherited handle list.
        let attributes = Attributes::new(&jobs, &handles)?;
        let mut startup: STARTUPINFOEXW = unsafe { zeroed() };
        startup.StartupInfo.cb = size_of::<STARTUPINFOEXW>() as u32;
        startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
        startup.StartupInfo.hStdInput = stdin_read.as_raw_handle();
        startup.StartupInfo.hStdOutput = output.as_raw_handle();
        startup.StartupInfo.hStdError = output.as_raw_handle();
        startup.lpAttributeList = attributes.pointer();
        let mut info: PROCESS_INFORMATION = unsafe { zeroed() };
        // Creation either fails without a child or atomically joins the job.
        // Incompatible enclosing jobs fail closed; there is no unowned retry.
        check(unsafe {
            CreateProcessW(
                application.as_ptr(),
                command.as_mut_ptr(),
                null(),
                null(),
                1,
                CREATE_SUSPENDED | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT | EXTENDED_STARTUPINFO_PRESENT,
                environment.as_ptr().cast(),
                directory.as_ptr(),
                &startup.StartupInfo,
                &mut info,
            )
        })?;
        let child = Self {
            job,
            // SAFETY: successful CreateProcessW returned these owned handles.
            process: unsafe { OwnedHandle::from_raw_handle(info.hProcess) },
            initial_thread: Some(unsafe { OwnedHandle::from_raw_handle(info.hThread) }),
            stdin: Some(stdin_write),
            pid: info.dwProcessId,
            stop_members: BTreeMap::new(),
            #[cfg(test)]
            stop_failures: 0,
        };
        let mut in_job = 0;
        check(unsafe { IsProcessInJob(child.process.as_raw_handle(), child.job.as_raw_handle(), &mut in_job) })?;
        if in_job == 0 {
            return Err(io::Error::other("driver did not join its owned job"));
        }
        Ok(child)
    }

    /// Consumes the suspended owner so a failed resume also tears it down.
    pub(crate) fn resume(mut self) -> io::Result<Self> {
        let thread = self
            .initial_thread
            .take()
            .ok_or_else(|| invalid("driver was already resumed"))?;
        // SAFETY: this is the initial thread created suspended above; no other
        // party owns this handle or is asked to change its suspend count.
        let previous = unsafe { ResumeThread(thread.as_raw_handle()) };
        if previous == u32::MAX {
            return Err(io::Error::last_os_error());
        }
        if previous != 1 {
            return Err(io::Error::other("unexpected driver suspend count"));
        }
        Ok(self)
    }

    pub(crate) fn id(&self) -> u32 {
        self.pid
    }

    pub(crate) fn has_exited(&self) -> io::Result<bool> {
        match unsafe { WaitForSingleObject(self.process.as_raw_handle(), 0) } {
            WAIT_OBJECT_0 => Ok(true),
            WAIT_TIMEOUT => Ok(false),
            _ => Err(io::Error::last_os_error()),
        }
    }

    #[cfg(test)]
    pub(crate) fn assert_member(&self, process: std::os::windows::io::BorrowedHandle<'_>) {
        let mut member = 0;
        check(unsafe { IsProcessInJob(process.as_raw_handle(), self.job.as_raw_handle(), &mut member) }).unwrap();
        assert_ne!(member, 0, "fixture helper must belong to this exact owned Job");
        let mut accounting: JOBOBJECT_BASIC_ACCOUNTING_INFORMATION = unsafe { zeroed() };
        check(unsafe {
            QueryInformationJobObject(
                self.job.as_raw_handle(),
                JobObjectBasicAccountingInformation,
                (&mut accounting as *mut JOBOBJECT_BASIC_ACCOUNTING_INFORMATION).cast(),
                size_of::<JOBOBJECT_BASIC_ACCOUNTING_INFORMATION>() as u32,
                null_mut(),
            )
        })
        .unwrap();
        eprintln!(
            "owned job before Off: total={}, active={}",
            accounting.TotalProcesses, accounting.ActiveProcesses
        );
    }

    #[cfg(test)]
    pub(crate) fn fail_stops(&mut self, count: u8) {
        self.stop_failures = count;
    }

    /// Close parent-liveness stdin, then allow a bounded graceful exit. Always
    /// terminate remaining descendants, even if the direct child already exited.
    /// The caller retains this owner on an error or cancelled wait so a later
    /// Off can verify the SAME job instead of treating a missing owner as done.
    /// Dropping the owner still triggers job-wide cleanup on shell exit.
    /// Success means the job has no active processes, not merely that a kill was
    /// requested. A timeout/error must not be treated as a successful restart.
    pub(crate) async fn stop(&mut self, grace: Duration) -> io::Result<()> {
        // Take custody before EOF can make a helper leave job accounting.
        // Keep these handles across a failed/cancelled stop. Historical members
        // that already exited are not part of this snapshot's completion claim.
        let snapshot = self.capture_stop_members();
        drop(self.stdin.take());
        #[cfg(test)]
        if self.stop_failures > 0 {
            self.stop_failures -= 1;
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "injected unconfirmed job teardown",
            ));
        }
        // Observation errors still reach job-wide cleanup. A suspended child's
        // stdin cannot be read, so do not delay its abort.
        if snapshot.is_ok() && self.initial_thread.is_none() && self.wait_empty(grace).await.unwrap_or(false) {
            return Ok(());
        }
        let later_snapshot = self.capture_stop_members();
        check(unsafe { TerminateJobObject(self.job.as_raw_handle(), 1) })?;
        if !self.wait_empty(FORCE_STOP_LIMIT).await? {
            return Err(io::Error::new(io::ErrorKind::TimedOut, "driver job did not terminate"));
        }
        snapshot.and(later_snapshot)
    }

    fn capture_stop_members(&mut self) -> io::Result<()> {
        self.capture_stop_members_with_capacity(16)
    }

    fn capture_stop_members_with_capacity(&mut self, mut capacity: usize) -> io::Result<()> {
        // x64 only: two DWORD counts occupy one usize; IDs are pointer-aligned.
        // Grow on truncation rather than silently omitting active members.
        loop {
            let mut storage = vec![0_usize; capacity + 1];
            let list = storage.as_mut_ptr().cast::<JOBOBJECT_BASIC_PROCESS_ID_LIST>();
            let ok = unsafe {
                QueryInformationJobObject(
                    self.job.as_raw_handle(),
                    JobObjectBasicProcessIdList,
                    list.cast(),
                    (storage.len() * size_of::<usize>()) as u32,
                    null_mut(),
                )
            };
            let assigned = unsafe { (*list).NumberOfAssignedProcesses } as usize;
            let count = unsafe { (*list).NumberOfProcessIdsInList } as usize;
            if ok == 0 || count < assigned {
                let error = io::Error::last_os_error();
                if ok == 0 && error.raw_os_error() != Some(234) {
                    // ERROR_MORE_DATA
                    return Err(error);
                }
                capacity = capacity.saturating_mul(2).max(assigned);
                if capacity > 65536 {
                    return Err(io::Error::other("driver job process list exceeds bounded snapshot"));
                }
                continue;
            }
            if count > capacity {
                return Err(io::Error::other("invalid driver job process list"));
            }
            for raw_pid in &storage[1..1 + count] {
                let pid = u32::try_from(*raw_pid).map_err(|_| io::Error::other("invalid job process id"))?;
                if pid == self.pid || self.stop_members.contains_key(&pid) {
                    continue;
                }
                let handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE, 0, pid) };
                if handle.is_null() {
                    // It may have exited since the snapshot. A missing handle
                    // alone never proves success: we still require job drain.
                    continue;
                }
                let handle = unsafe { OwnedHandle::from_raw_handle(handle) };
                let mut member = 0;
                check(unsafe { IsProcessInJob(handle.as_raw_handle(), self.job.as_raw_handle(), &mut member) })?;
                if member != 0 {
                    self.stop_members.insert(pid, handle);
                }
            }
            return Ok(());
        }
    }

    fn stop_members_signaled(&self) -> io::Result<bool> {
        for handle in std::iter::once(&self.process).chain(self.stop_members.values()) {
            match unsafe { WaitForSingleObject(handle.as_raw_handle(), 0) } {
                WAIT_OBJECT_0 => {}
                WAIT_TIMEOUT => return Ok(false),
                _ => return Err(io::Error::last_os_error()),
            }
        }
        Ok(true)
    }

    async fn wait_empty(&self, limit: Duration) -> io::Result<bool> {
        let deadline = tokio::time::Instant::now() + limit;
        loop {
            let mut accounting: JOBOBJECT_BASIC_ACCOUNTING_INFORMATION = unsafe { zeroed() };
            check(unsafe {
                QueryInformationJobObject(
                    self.job.as_raw_handle(),
                    JobObjectBasicAccountingInformation,
                    (&mut accounting as *mut JOBOBJECT_BASIC_ACCOUNTING_INFORMATION).cast(),
                    size_of::<JOBOBJECT_BASIC_ACCOUNTING_INFORMATION>() as u32,
                    null_mut(),
                )
            })?;
            if accounting.ActiveProcesses == 0 && self.stop_members_signaled()? {
                return Ok(true);
            }
            if tokio::time::Instant::now() >= deadline {
                return Ok(false);
            }
            tokio::time::sleep_until((tokio::time::Instant::now() + POLL_INTERVAL).min(deadline)).await;
        }
    }
}

// No custom Drop is necessary: OwnedHandle closes the job even on panic or
// cancellation, and the OS closes it if the shell is terminated outright.

fn require_ordinary_user() -> io::Result<()> {
    let mut token = null_mut();
    check(unsafe { OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) })?;
    let token = unsafe { OwnedHandle::from_raw_handle(token) };
    let mut elevation: TOKEN_ELEVATION = unsafe { zeroed() };
    let mut size = 0;
    check(unsafe {
        GetTokenInformation(
            token.as_raw_handle(),
            TokenElevation,
            (&mut elevation as *mut TOKEN_ELEVATION).cast(),
            size_of::<TOKEN_ELEVATION>() as u32,
            &mut size,
        )
    })?;
    if elevation.TokenIsElevated != 0 {
        return Err(io::Error::new(io::ErrorKind::PermissionDenied, "elevated_shell"));
    }
    Ok(())
}

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, message)
}

fn check(success: i32) -> io::Result<()> {
    if success == 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

unsafe fn owned(handle: HANDLE) -> io::Result<OwnedHandle> {
    if handle.is_null() {
        Err(io::Error::last_os_error())
    } else {
        // SAFETY: callers transfer a newly created non-null Win32 handle.
        Ok(unsafe { OwnedHandle::from_raw_handle(handle) })
    }
}

fn stdin_pipe() -> io::Result<(OwnedHandle, OwnedHandle)> {
    let (mut read, mut write) = (null_mut(), null_mut());
    check(unsafe { CreatePipe(&mut read, &mut write, null(), 0) })?;
    let read = unsafe { OwnedHandle::from_raw_handle(read) };
    let write = unsafe { OwnedHandle::from_raw_handle(write) };
    check(unsafe { SetHandleInformation(read.as_raw_handle(), HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT) })?;
    Ok((read, write))
}

/// Pointer-aligned opaque Win32 storage. The borrowed job/stdio arrays must
/// remain alive until after DeleteProcThreadAttributeList.
struct Attributes<'a> {
    storage: Vec<usize>,
    _values: std::marker::PhantomData<&'a [HANDLE]>,
}

impl<'a> Attributes<'a> {
    fn new(jobs: &'a [HANDLE], handles: &'a [HANDLE]) -> io::Result<Self> {
        let mut bytes = 0;
        unsafe { InitializeProcThreadAttributeList(null_mut(), 2, 0, &mut bytes) };
        if bytes == 0 {
            return Err(io::Error::last_os_error());
        }
        let mut storage = vec![0_usize; bytes.div_ceil(size_of::<usize>())];
        check(unsafe { InitializeProcThreadAttributeList(storage.as_mut_ptr().cast(), 2, 0, &mut bytes) })?;
        let list = Self {
            storage,
            _values: std::marker::PhantomData,
        };
        for (attribute, values) in [
            (PROC_THREAD_ATTRIBUTE_JOB_LIST, jobs),
            (PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handles),
        ] {
            check(unsafe {
                UpdateProcThreadAttribute(
                    list.pointer(),
                    0,
                    attribute as usize,
                    values.as_ptr().cast(),
                    std::mem::size_of_val(values),
                    null_mut(),
                    null(),
                )
            })?;
        }
        Ok(list)
    }

    fn pointer(&self) -> LPPROC_THREAD_ATTRIBUTE_LIST {
        self.storage.as_ptr().cast_mut().cast()
    }
}

impl Drop for Attributes<'_> {
    fn drop(&mut self) {
        unsafe { DeleteProcThreadAttributeList(self.pointer()) };
    }
}

fn wide(value: &OsStr) -> io::Result<Vec<u16>> {
    let mut result: Vec<_> = value.encode_wide().collect();
    if result.contains(&0) {
        return Err(invalid("NUL in process launch input"));
    }
    result.push(0);
    Ok(result)
}

fn command_line(executable: &OsStr, args: &[OsString]) -> io::Result<Vec<u16>> {
    let mut result = Vec::new();
    // Direct native executable only: quote for the MSVC/Rust argv parser, never
    // cmd.exe. Every argument is quoted, including empty strings.
    for value in std::iter::once(executable).chain(args.iter().map(OsString::as_os_str)) {
        if !result.is_empty() {
            result.push(b' ' as u16);
        }
        result.push(b'"' as u16);
        let mut slashes = 0;
        for unit in wide(value)?.into_iter().take_while(|unit| *unit != 0) {
            if unit == b'\\' as u16 {
                slashes += 1;
                continue;
            }
            let count = if unit == b'"' as u16 { slashes * 2 + 1 } else { slashes };
            result.extend(std::iter::repeat_n(b'\\' as u16, count));
            result.push(unit);
            slashes = 0;
        }
        result.extend(std::iter::repeat_n(b'\\' as u16, slashes * 2));
        result.push(b'"' as u16);
    }
    result.push(0);
    if result.len() > 32767 {
        return Err(invalid("driver command line too long"));
    }
    Ok(result)
}

pub(crate) fn driver_environment(policy: &Path, desktop_policy: Option<&Path>) -> Vec<(OsString, OsString)> {
    // No PATH, credentials, arbitrary CUA switches or parent environment leaks.
    let mut env: Vec<_> = [
        "SystemRoot",
        "WINDIR",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
    ]
    .into_iter()
    .filter_map(|key| std::env::var_os(key).map(|value| (key.into(), value)))
    .collect();
    env.extend([
        ("CUA_DRIVER_EMBEDDED".into(), "1".into()),
        ("CUA_DRIVER_RS_TELEMETRY_ENABLED".into(), "0".into()),
        ("CUA_DRIVER_RS_UPDATE_CHECK".into(), "0".into()),
        (
            "CUA_DRIVER_EMBEDDED_HOST_PID".into(),
            std::process::id().to_string().into(),
        ),
        ("CUA_DRIVER_MANAGED_POLICY_FILE".into(), policy.as_os_str().to_owned()),
        ("CUA_DRIVER_WINDOW_CHANGE_TIMEOUT_MS".into(), "500".into()),
    ]);
    if let Some(path) = desktop_policy {
        env.push((
            "AVIBE_WINDOWS_DESKTOP_CONTROL_POLICY".into(),
            path.as_os_str().to_owned(),
        ));
    }
    env
}

fn environment_block(environment: &[(OsString, OsString)]) -> io::Result<Vec<u16>> {
    // Environment keys are deliberately ASCII: the platform and pinned driver
    // keys needed by the eventual adapter are ASCII, with no ambiguous casing.
    let mut entries = Vec::new();
    for (key, value) in environment {
        let key = key
            .to_str()
            .filter(|key| !key.is_empty() && key.is_ascii() && !key.contains(['=', '\0']))
            .ok_or_else(|| invalid("invalid driver environment key"))?;
        let value = wide(value)?;
        entries.push((key.to_ascii_uppercase(), value));
    }
    entries.sort_by(|a, b| a.0.cmp(&b.0));
    if entries.windows(2).any(|pair| pair[0].0 == pair[1].0) {
        return Err(invalid("duplicate driver environment key"));
    }
    let mut result = Vec::new();
    for (key, value) in entries {
        result.extend(key.encode_utf16());
        result.push(b'=' as u16);
        result.extend(value);
    }
    if result.is_empty() {
        result.push(0);
    }
    result.push(0);
    Ok(result)
}
