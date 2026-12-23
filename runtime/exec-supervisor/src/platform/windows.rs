//! Windows Job Object process ownership.

use std::collections::{BTreeMap, HashSet};
use std::ffi::{OsStr, c_void};
use std::fs::File;
use std::io::Read;
use std::mem::size_of;
use std::os::windows::ffi::OsStrExt;
use std::os::windows::io::{FromRawHandle, RawHandle};
use std::path::Path;
use std::thread;
use std::time::{Duration, Instant};

use windows_sys::Win32::Foundation::{
    CloseHandle, ERROR_MORE_DATA, GENERIC_READ, GetLastError, HANDLE, HANDLE_FLAG_INHERIT,
    INVALID_HANDLE_VALUE, SetHandleInformation, WAIT_FAILED, WAIT_OBJECT_0, WAIT_TIMEOUT,
};
use windows_sys::Win32::Security::SECURITY_ATTRIBUTES;
use windows_sys::Win32::Storage::FileSystem::{
    CreateFileW, FILE_ATTRIBUTE_NORMAL, FILE_SHARE_READ, FILE_SHARE_WRITE, OPEN_EXISTING,
};
use windows_sys::Win32::System::Console::{
    GetStdHandle, STD_ERROR_HANDLE, STD_INPUT_HANDLE, STD_OUTPUT_HANDLE,
};
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JobObjectBasicProcessIdList,
    JobObjectExtendedLimitInformation, QueryInformationJobObject, SetInformationJobObject,
    TerminateJobObject,
};
use windows_sys::Win32::System::Pipes::CreatePipe;
use windows_sys::Win32::System::ProcessStatus::{GetProcessMemoryInfo, PROCESS_MEMORY_COUNTERS};
use windows_sys::Win32::System::SystemInformation::{GlobalMemoryStatusEx, MEMORYSTATUSEX};
use windows_sys::Win32::System::Threading::{
    CREATE_NO_WINDOW, CREATE_SUSPENDED, CREATE_UNICODE_ENVIRONMENT, CreateProcessW,
    GetExitCodeProcess, GetProcessTimes, OpenProcess, PROCESS_INFORMATION,
    PROCESS_QUERY_LIMITED_INFORMATION, ResumeThread, STARTF_USESTDHANDLES, STARTUPINFOW,
    TerminateProcess, WaitForSingleObject,
};

use crate::platform::{CloseFailure, Closed};
use crate::protocol::Request;

const FILETIME_EPOCH_DELTA: u64 = 116_444_736_000_000_000;

pub(crate) struct Spawned {
    pub command: Managed,
    pub stdout: Box<dyn Read + Send>,
    pub stderr: Box<dyn Read + Send>,
}

pub(crate) struct Managed {
    job: HANDLE,
    process: HANDLE,
    pid: u32,
    root_created: Option<f64>,
    known_descendants: BTreeMap<u32, f64>,
    handles_open: bool,
}

struct Owned(HANDLE);

impl Owned {
    fn new(handle: HANDLE) -> Self {
        Self(handle)
    }

    fn get(&self) -> HANDLE {
        self.0
    }

    fn into_raw(mut self) -> HANDLE {
        let handle = self.0;
        self.0 = 0;
        handle
    }
}

impl Drop for Owned {
    fn drop(&mut self) {
        if self.0 != 0 && self.0 != INVALID_HANDLE_VALUE {
            unsafe {
                CloseHandle(self.0);
            }
        }
    }
}

fn wide(value: &str) -> Result<Vec<u16>, String> {
    if value.contains('\0') {
        return Err("ValueError: embedded null character".to_string());
    }
    Ok(OsStr::new(value).encode_wide().chain(Some(0)).collect())
}

fn last_error(operation: &str) -> String {
    let code = unsafe { GetLastError() };
    format!("OSError: {operation} failed with Windows error {code}")
}

fn environment_block(env: &BTreeMap<String, String>) -> Result<Vec<u16>, String> {
    let mut entries: Vec<(&String, &String)> = env.iter().collect();
    entries.sort_by(|left, right| {
        left.0
            .to_ascii_uppercase()
            .cmp(&right.0.to_ascii_uppercase())
            .then_with(|| left.0.cmp(right.0))
    });
    let mut block = Vec::new();
    for (key, value) in entries {
        if key.contains('\0') || value.contains('\0') {
            return Err("ValueError: embedded null character".to_string());
        }
        block.extend(OsStr::new(key).encode_wide());
        block.push(b'=' as u16);
        block.extend(OsStr::new(value).encode_wide());
        block.push(0);
    }
    block.push(0);
    Ok(block)
}

fn filetime_to_unix(creation: windows_sys::Win32::Foundation::FILETIME) -> f64 {
    let raw = ((creation.dwHighDateTime as u64) << 32) | creation.dwLowDateTime as u64;
    ((raw - FILETIME_EPOCH_DELTA) as f64) / 10_000_000.0
}

fn process_identity(pid: u32) -> Option<f64> {
    let owned = Owned::new(unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) });
    (owned.get() != 0)
        .then(|| creation_time(owned.get()))
        .flatten()
}

fn creation_time(handle: HANDLE) -> Option<f64> {
    let mut creation = windows_sys::Win32::Foundation::FILETIME {
        dwLowDateTime: 0,
        dwHighDateTime: 0,
    };
    let mut exit = creation;
    let mut kernel = creation;
    let mut user = creation;
    let ok = unsafe { GetProcessTimes(handle, &mut creation, &mut exit, &mut kernel, &mut user) };
    if ok == 0 {
        return None;
    }
    Some(filetime_to_unix(creation))
}

fn process_rss(handle: HANDLE) -> Option<u64> {
    let mut counters: PROCESS_MEMORY_COUNTERS = unsafe { std::mem::zeroed() };
    counters.cb = size_of::<PROCESS_MEMORY_COUNTERS>() as u32;
    let ok = unsafe { GetProcessMemoryInfo(handle, &mut counters, counters.cb) };
    (ok != 0).then_some(counters.WorkingSetSize as u64)
}

pub fn process_gone(pid: u32, created: f64) -> bool {
    use windows_sys::Win32::Foundation::ERROR_INVALID_PARAMETER;
    let process =
        Owned::new(unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | 0x00100000, 0, pid) });
    if process.get() == 0 {
        return unsafe { GetLastError() == ERROR_INVALID_PARAMETER };
    }
    (unsafe { WaitForSingleObject(process.get(), 0) == WAIT_OBJECT_0 })
        || creation_time(process.get()).is_some_and(|t| (t - created).abs() > 0.000001)
}

fn visit_tree(root: u32, rights: u32, mut visit: impl FnMut(u32, HANDLE)) {
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, PROCESSENTRY32W, Process32FirstW, Process32NextW,
        TH32CS_SNAPPROCESS,
    };
    let snapshot = Owned::new(unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) });
    if snapshot.get() == INVALID_HANDLE_VALUE {
        return;
    }
    let mut entry: PROCESSENTRY32W = unsafe { std::mem::zeroed() };
    entry.dwSize = size_of::<PROCESSENTRY32W>() as u32;
    let mut pairs = Vec::new();
    let mut ok = unsafe { Process32FirstW(snapshot.get(), &mut entry) };
    while ok != 0 {
        pairs.push((entry.th32ProcessID, entry.th32ParentProcessID));
        ok = unsafe { Process32NextW(snapshot.get(), &mut entry) };
    }
    // A child of a previous owner of the PID must never count or be killed.
    let parents: BTreeMap<_, _> = pairs.iter().copied().collect();
    let mut live = BTreeMap::new();
    let mut owned = Vec::new();
    for pid in super::tree(root, pairs.into_iter()) {
        let handle =
            Owned::new(unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | rights, 0, pid) });
        if handle.get() == 0 {
            continue;
        }
        let Some(created) = creation_time(handle.get()) else {
            continue;
        };
        if pid == root
            || parents
                .get(&pid)
                .and_then(|ppid| live.get(ppid))
                .is_some_and(|t| *t <= created)
        {
            live.insert(pid, created);
            owned.push((pid, handle));
        }
    }
    for (pid, handle) in owned.iter().rev() {
        visit(*pid, handle.get());
    }
}

pub fn tree_rss(root: u32) -> u64 {
    let mut total = 0u64;
    visit_tree(root, 0, |_, handle| {
        total = total.saturating_add(process_rss(handle).unwrap_or_default());
    });
    total
}

pub fn kill_descendants(root: u32) {
    use windows_sys::Win32::System::Threading::PROCESS_TERMINATE;
    visit_tree(root, PROCESS_TERMINATE, |pid, handle| {
        if root != pid {
            unsafe {
                TerminateProcess(handle, 1);
            }
        }
    });
}

pub fn host_available_bytes() -> Result<u64, String> {
    let mut memory: MEMORYSTATUSEX = unsafe { std::mem::zeroed() };
    memory.dwLength = size_of::<MEMORYSTATUSEX>() as u32;
    let ok = unsafe { GlobalMemoryStatusEx(&mut memory) };
    if ok == 0 {
        return Err(last_error("GlobalMemoryStatusEx"));
    }
    Ok(memory.ullAvailPhys)
}

fn shell_path() -> Result<String, String> {
    if let Ok(comspec) = std::env::var("ComSpec")
        && !comspec.is_empty()
    {
        return Ok(comspec);
    }
    let system_root = std::env::var("SystemRoot").unwrap_or_default();
    if system_root.is_empty() {
        return Err(
            "FileNotFoundError: shell not found: neither %ComSpec% nor %SystemRoot% is set"
                .to_string(),
        );
    }
    let path = Path::new(&system_root).join("System32").join("cmd.exe");
    if !path.is_absolute() {
        return Err(
            "FileNotFoundError: shell not found: neither %ComSpec% nor %SystemRoot% is set"
                .to_string(),
        );
    }
    Ok(path.to_string_lossy().into_owned())
}

fn make_standard_handles_private() {
    for identifier in [STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE] {
        let handle = unsafe { GetStdHandle(identifier) };
        if handle != 0 && handle != INVALID_HANDLE_VALUE {
            unsafe {
                SetHandleInformation(handle, HANDLE_FLAG_INHERIT, 0);
            }
        }
    }
}

pub(crate) fn spawn(request: &Request) -> Result<Spawned, String> {
    make_standard_handles_private();
    let shell = shell_path()?;
    // CPython passes a string command unchanged to CreateProcess, wrapped
    // only in the shell form `comspec /c "command"`.
    let command_line = format!("{} /c \"{}\"", shell, request.command);
    let mut command_line_wide = wide(&command_line)?;
    let shell_wide = wide(&shell)?;
    let cwd_wide = request.cwd.as_deref().map(wide).transpose()?;
    let env_block = request.env.as_ref().map(environment_block).transpose()?;

    let job = Owned::new(unsafe { CreateJobObjectW(std::ptr::null(), std::ptr::null()) });
    if job.get() == 0 {
        return Err(last_error("CreateJobObjectW"));
    }
    let mut limits: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = unsafe { std::mem::zeroed() };
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    if unsafe {
        SetInformationJobObject(
            job.get(),
            JobObjectExtendedLimitInformation,
            &limits as *const _ as *const c_void,
            size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        )
    } == 0
    {
        return Err(last_error("SetInformationJobObject"));
    }

    let attributes = SECURITY_ATTRIBUTES {
        nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
        lpSecurityDescriptor: std::ptr::null_mut(),
        bInheritHandle: 1,
    };
    let mut pipes = Vec::new();
    for _ in 0..2 {
        let mut read: HANDLE = 0;
        let mut write: HANDLE = 0;
        if unsafe { CreatePipe(&mut read, &mut write, &attributes, 0) } == 0 {
            return Err(last_error("CreatePipe"));
        }
        let read = Owned::new(read);
        let write = Owned::new(write);
        if unsafe { SetHandleInformation(read.get(), HANDLE_FLAG_INHERIT, 0) } == 0 {
            return Err(last_error("SetHandleInformation"));
        }
        pipes.push((read, write));
    }
    let (stdout_read, stdout_write) = pipes.remove(0);
    let (stderr_read, stderr_write) = pipes.remove(0);
    let null_input = Owned::new(unsafe {
        CreateFileW(
            wide("NUL")?.as_ptr(),
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            &attributes,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            0,
        )
    });
    if null_input.get() == INVALID_HANDLE_VALUE || null_input.get() == 0 {
        return Err(last_error("CreateFileW(NUL)"));
    }

    let mut startup: STARTUPINFOW = unsafe { std::mem::zeroed() };
    startup.cb = size_of::<STARTUPINFOW>() as u32;
    startup.dwFlags = STARTF_USESTDHANDLES;
    startup.hStdInput = null_input.get();
    startup.hStdOutput = stdout_write.get();
    startup.hStdError = stderr_write.get();
    let mut flags = CREATE_NO_WINDOW | CREATE_SUSPENDED;
    if env_block.is_some() {
        flags |= CREATE_UNICODE_ENVIRONMENT;
    }
    let environment: *const c_void = env_block
        .as_ref()
        .map_or(std::ptr::null(), |block| block.as_ptr() as *const c_void);
    let current_directory: *const u16 = cwd_wide
        .as_ref()
        .map_or(std::ptr::null(), |directory| directory.as_ptr());
    let mut process_info: PROCESS_INFORMATION = unsafe { std::mem::zeroed() };
    let created = unsafe {
        CreateProcessW(
            shell_wide.as_ptr(),
            command_line_wide.as_mut_ptr(),
            std::ptr::null(),
            std::ptr::null(),
            1,
            flags,
            environment,
            current_directory,
            &startup,
            &mut process_info,
        )
    };
    if created == 0 {
        return Err(last_error("CreateProcessW"));
    }
    let process = Owned::new(process_info.hProcess);
    let thread = Owned::new(process_info.hThread);
    drop(stdout_write);
    drop(stderr_write);
    drop(null_input);
    if unsafe { AssignProcessToJobObject(job.get(), process.get()) } == 0 {
        let error = last_error("AssignProcessToJobObject");
        unsafe {
            TerminateProcess(process.get(), 1);
        }
        return Err(error);
    }
    if unsafe { ResumeThread(thread.get()) } == u32::MAX {
        let error = last_error("ResumeThread");
        unsafe {
            TerminateJobObject(job.get(), 1);
        }
        return Err(error);
    }
    drop(thread);
    let pid = process_info.dwProcessId;
    let root_created = process_identity(pid);
    Ok(Spawned {
        command: Managed {
            job: job.into_raw(),
            process: process.into_raw(),
            pid,
            root_created,
            known_descendants: BTreeMap::new(),
            handles_open: true,
        },
        stdout: Box::new(unsafe { File::from_raw_handle(stdout_read.into_raw() as RawHandle) }),
        stderr: Box::new(unsafe { File::from_raw_handle(stderr_read.into_raw() as RawHandle) }),
    })
}

impl Managed {
    fn job_pids(&self) -> Result<Vec<u32>, String> {
        let mut capacity = 64usize;
        loop {
            let bytes = 8 + capacity * size_of::<usize>();
            let words = bytes.div_ceil(size_of::<usize>());
            let mut buffer = vec![0usize; words];
            let ok = unsafe {
                QueryInformationJobObject(
                    self.job,
                    JobObjectBasicProcessIdList,
                    buffer.as_mut_ptr() as *mut c_void,
                    (buffer.len() * size_of::<usize>()) as u32,
                    std::ptr::null_mut(),
                )
            };
            if ok == 0 {
                let error = unsafe { GetLastError() };
                if error == ERROR_MORE_DATA && capacity < 1_000_000 {
                    capacity = capacity.saturating_mul(2);
                    continue;
                }
                return Err(format!(
                    "OSError: QueryInformationJobObject failed with Windows error {error}"
                ));
            }
            let assigned = unsafe { *(buffer.as_ptr() as *const u32) };
            let count = unsafe { *(buffer.as_ptr().cast::<u8>().add(4) as *const u32) } as usize;
            if (assigned as usize) > count && capacity < assigned as usize + 1 {
                capacity = (assigned as usize + 1).max(capacity.saturating_mul(2));
                continue;
            }
            let count = count.min(capacity);
            let base = buffer.as_ptr().cast::<u8>();
            let mut pids = Vec::with_capacity(count);
            for index in 0..count {
                let pid =
                    unsafe { *(base.add(8 + index * size_of::<usize>()) as *const usize) as u32 };
                pids.push(pid);
            }
            return Ok(pids);
        }
    }

    pub(crate) fn sample(&mut self) -> Result<(u64, usize), String> {
        let pids = self.job_pids()?;
        let mut seen = HashSet::new();
        let mut rss = 0u64;
        let mut count = 0usize;
        for pid in pids {
            let handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
            if handle == 0 {
                continue;
            }
            let owned = Owned::new(handle);
            let mut creation = windows_sys::Win32::Foundation::FILETIME {
                dwLowDateTime: 0,
                dwHighDateTime: 0,
            };
            let mut exit = creation;
            let mut kernel = creation;
            let mut user = creation;
            let times_ok = unsafe {
                GetProcessTimes(
                    owned.get(),
                    &mut creation,
                    &mut exit,
                    &mut kernel,
                    &mut user,
                )
            };
            let Some(bytes) = process_rss(owned.get()) else {
                continue;
            };
            if times_ok == 0 {
                continue;
            }
            let created = filetime_to_unix(creation);
            if pid != self.pid {
                self.known_descendants.insert(pid, created);
                seen.insert(pid);
            }
            rss = rss.saturating_add(bytes);
            count += 1;
        }
        self.known_descendants.retain(|pid, _| seen.contains(pid));
        Ok((rss, count))
    }

    pub(crate) fn finished(&self) -> bool {
        unsafe { WaitForSingleObject(self.process, 0) == WAIT_OBJECT_0 }
    }

    fn remaining_descendants(&self) -> Result<(bool, Vec<(u32, f64)>), String> {
        let mut any = false;
        let mut watch = Vec::new();
        for pid in self.job_pids()? {
            if pid == self.pid {
                continue;
            }
            any = true;
            if let Some(created) = process_identity(pid) {
                watch.push((pid, created));
            } else {
                // A partial list cannot prove that the entire tree is gone.
                return Ok((true, Vec::new()));
            }
        }
        Ok((any, watch))
    }

    fn current_watch(&self) -> Vec<(u32, f64)> {
        let mut watch = Vec::new();
        let mut seen = HashSet::new();
        let (Some(root), Ok(pids)) = (self.root_created, self.job_pids()) else {
            return Vec::new();
        };
        for pid in pids {
            let Some(created) = process_identity(pid) else {
                return Vec::new();
            };
            if seen.insert(pid) {
                watch.push((pid, created));
            }
        }
        for (&pid, &created) in &self.known_descendants {
            if seen.insert(pid) {
                watch.push((pid, created));
            }
        }
        if seen.insert(self.pid) {
            watch.push((self.pid, root));
        }
        watch
    }

    fn close_handles(&mut self) {
        if !self.handles_open {
            return;
        }
        self.handles_open = false;
        unsafe {
            if self.job != 0 && self.job != INVALID_HANDLE_VALUE {
                CloseHandle(self.job);
            }
            if self.process != 0 && self.process != INVALID_HANDLE_VALUE {
                CloseHandle(self.process);
            }
        }
    }

    pub(crate) fn close(&mut self) -> Result<Closed, CloseFailure> {
        let sample_error = self.sample().err();
        let _ = unsafe { TerminateJobObject(self.job, 1) };
        let waited = unsafe { WaitForSingleObject(self.process, 3_000) };
        if waited == WAIT_TIMEOUT || waited == WAIT_FAILED {
            return Err(CloseFailure {
                message: "OSError: timed out waiting for command".to_string(),
                watch: self.current_watch(),
            });
        }
        let cleanup_deadline = Instant::now() + Duration::from_secs(2);
        loop {
            match self.remaining_descendants() {
                Ok((false, _)) => break,
                Ok((true, watch)) if Instant::now() < cleanup_deadline => {
                    thread::sleep(Duration::from_millis(25));
                    let _ = watch;
                }
                Ok((true, watch)) => {
                    self.close_handles();
                    return Err(CloseFailure {
                        message: "RuntimeError: Command descendants survived cleanup".to_string(),
                        watch,
                    });
                }
                Err(error) => {
                    self.close_handles();
                    return Err(CloseFailure {
                        message: error,
                        watch: Vec::new(),
                    });
                }
            }
        }
        let mut code = 0u32;
        if unsafe { GetExitCodeProcess(self.process, &mut code) } == 0 {
            let error = last_error("GetExitCodeProcess");
            self.close_handles();
            return Err(CloseFailure {
                message: error,
                watch: Vec::new(),
            });
        }
        self.close_handles();
        if let Some(error) = sample_error {
            return Err(CloseFailure {
                message: error,
                watch: Vec::new(),
            });
        }
        Ok(Closed {
            returncode: Some(i64::from(code)),
        })
    }
}

impl Drop for Managed {
    fn drop(&mut self) {
        self.close_handles();
    }
}
