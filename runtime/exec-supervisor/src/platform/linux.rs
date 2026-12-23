//! Linux process-group ownership and `/proc` based sampling.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::io::{ErrorKind, Read};
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::thread;
use std::time::{Duration, Instant};

use crate::platform::{CloseFailure, Closed};
use crate::protocol::Request;

pub(crate) struct Spawned {
    pub command: Managed,
    pub stdout: Box<dyn Read + Send>,
    pub stderr: Box<dyn Read + Send>,
}

struct ProcStat {
    state: char,
    ppid: u32,
    start_ticks: u64,
}

pub(crate) struct Managed {
    child: Child,
    pid: u32,
    root_ticks: u64,
    known: BTreeMap<u32, u64>,
    boot_time: f64,
    hz: f64,
    page_size: u64,
    root_reaped: bool,
}

fn parse_stat(text: &str) -> Option<ProcStat> {
    let tail = &text[text.rfind(')')? + 1..];
    let fields: Vec<&str> = tail.split_whitespace().collect();
    Some(ProcStat {
        state: fields.first()?.chars().next()?,
        ppid: fields.get(1)?.parse().ok()?,
        start_ticks: fields.get(19)?.parse().ok()?,
    })
}

fn read_stat(pid: u32) -> Result<Option<ProcStat>, String> {
    match fs::read_to_string(format!("/proc/{pid}/stat")) {
        Ok(text) => parse_stat(&text)
            .map(Some)
            .ok_or_else(|| format!("RuntimeError: malformed /proc/{pid}/stat")),
        Err(error)
            if error.kind() == ErrorKind::NotFound || error.raw_os_error() == Some(libc::ESRCH) =>
        {
            Ok(None)
        }
        Err(error) => Err(format!("OSError: reading /proc/{pid}/stat: {error}")),
    }
}

fn rss_bytes(pid: u32, page_size: u64) -> Result<Option<u64>, String> {
    match fs::read_to_string(format!("/proc/{pid}/statm")) {
        Ok(text) => {
            let resident = text
                .split_whitespace()
                .nth(1)
                .and_then(|value| value.parse::<u64>().ok())
                .ok_or_else(|| format!("RuntimeError: malformed /proc/{pid}/statm"))?;
            Ok(Some(resident.saturating_mul(page_size)))
        }
        Err(error)
            if error.kind() == ErrorKind::NotFound || error.raw_os_error() == Some(libc::ESRCH) =>
        {
            Ok(None)
        }
        Err(error) => Err(format!("OSError: reading /proc/{pid}/statm: {error}")),
    }
}

fn boot_time() -> Result<f64, String> {
    let text = fs::read_to_string("/proc/stat")
        .map_err(|error| format!("OSError: reading /proc/stat: {error}"))?;
    for line in text.lines() {
        if let Some(value) = line.strip_prefix("btime ") {
            return value
                .trim()
                .parse::<f64>()
                .map_err(|error| format!("RuntimeError: invalid btime: {error}"));
        }
    }
    Err("RuntimeError: btime missing from /proc/stat".to_string())
}

fn clock_ticks() -> f64 {
    let value = unsafe { libc::sysconf(libc::_SC_CLK_TCK) };
    if value > 0 { value as f64 } else { 100.0 }
}

fn page_size() -> u64 {
    let value = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
    if value > 0 { value as u64 } else { 4096 }
}

pub fn host_available_bytes() -> Result<u64, String> {
    let text = fs::read_to_string("/proc/meminfo")
        .map_err(|error| format!("OSError: reading /proc/meminfo: {error}"))?;
    for line in text.lines() {
        if let Some(value) = line.strip_prefix("MemAvailable:") {
            let kib = value
                .split_whitespace()
                .next()
                .and_then(|value| value.parse::<u64>().ok())
                .ok_or_else(|| "RuntimeError: invalid MemAvailable".to_string())?;
            return Ok(kib.saturating_mul(1024));
        }
    }
    Err("RuntimeError: MemAvailable missing from /proc/meminfo".to_string())
}

pub(crate) fn spawn(request: &Request) -> Result<Spawned, String> {
    let mut command = Command::new("/bin/sh");
    command
        .arg("-c")
        .arg(&request.command)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .process_group(0);
    if let Some(cwd) = &request.cwd {
        command.current_dir(cwd);
    }
    if let Some(env) = &request.env {
        command.env_clear();
        command.envs(env);
    }
    let boot_time = boot_time()?;
    let hz = clock_ticks();
    let page_size = page_size();
    let mut child = command
        .spawn()
        .map_err(|error| format!("OSError: {error}"))?;
    let pid = child.id();
    let root_ticks = match read_stat(pid) {
        Ok(Some(stat)) => stat.start_ticks,
        Ok(None) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err("RuntimeError: command exited before it could be observed".to_string());
        }
        Err(error) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err(error);
        }
    };
    let stdout = match child.stdout.take() {
        Some(stream) => Box::new(stream),
        None => {
            let _ = child.kill();
            let _ = child.wait();
            return Err("RuntimeError: command stdout pipe unavailable".to_string());
        }
    };
    let stderr = match child.stderr.take() {
        Some(stream) => Box::new(stream),
        None => {
            let _ = child.kill();
            let _ = child.wait();
            return Err("RuntimeError: command stderr pipe unavailable".to_string());
        }
    };
    Ok(Spawned {
        command: Managed {
            child,
            pid,
            root_ticks,
            known: BTreeMap::new(),
            boot_time,
            hz,
            page_size,
            root_reaped: false,
        },
        stdout,
        stderr,
    })
}

fn snapshot() -> HashMap<u32, ProcStat> {
    let mut processes = HashMap::new();
    let Ok(entries) = fs::read_dir("/proc") else {
        return processes;
    };
    for entry in entries.flatten() {
        let Some(pid) = entry
            .file_name()
            .to_str()
            .and_then(|name| name.parse::<u32>().ok())
        else {
            continue;
        };
        if let Ok(Some(stat)) = read_stat(pid) {
            processes.insert(pid, stat);
        }
    }
    processes
}

pub fn process_gone(pid: u32, created: f64) -> bool {
    match read_stat(pid) {
        Ok(None) => true,
        Ok(Some(stat)) if matches!(stat.state, 'Z' | 'X' | 'x') => true,
        Ok(Some(stat)) => boot_time().is_ok_and(|boot| {
            let hz = clock_ticks();
            (boot + stat.start_ticks as f64 / hz - created).abs() > 0.5 / hz
        }),
        Err(_) => false,
    }
}

fn visit_tree(root: u32, mut visit: impl FnMut(u32)) {
    let processes = snapshot();
    let ids = super::tree(root, processes.iter().map(|(&pid, s)| (pid, s.ppid)));
    for pid in ids.into_iter().rev() {
        if let Some(original) = processes.get(&pid)
            && let Ok(Some(now)) = read_stat(pid)
            && original.start_ticks == now.start_ticks
        {
            visit(pid);
        }
    }
}

pub fn tree_rss(root: u32) -> u64 {
    let mut total = 0u64;
    let page = page_size();
    visit_tree(root, |pid| {
        if let Ok(Some(rss)) = rss_bytes(pid, page) {
            total = total.saturating_add(rss);
        }
    });
    total
}

/// Called only while the client owns the unreaped supervisor process.
pub fn kill_descendants(root: u32) {
    visit_tree(root, |pid| {
        if pid != root && pid > 1 {
            unsafe {
                libc::kill(pid as i32, libc::SIGKILL);
            }
        }
    });
}

impl Managed {
    fn live(
        &self,
        pid: u32,
        ticks: u64,
        processes: &HashMap<u32, ProcStat>,
    ) -> Result<bool, String> {
        match processes.get(&pid) {
            Some(stat) if stat.start_ticks == ticks => Ok(!matches!(stat.state, 'Z' | 'X' | 'x')),
            Some(_) => Ok(false),
            None => match read_stat(pid)? {
                Some(stat) => {
                    Ok(stat.start_ticks == ticks && !matches!(stat.state, 'Z' | 'X' | 'x'))
                }
                None => Ok(false),
            },
        }
    }

    pub(crate) fn sample(&mut self) -> Result<(u64, usize), String> {
        let processes = snapshot();
        let mut children: HashMap<u32, Vec<u32>> = HashMap::new();
        for (&pid, stat) in &processes {
            children.entry(stat.ppid).or_default().push(pid);
        }
        let mut queue: Vec<(u32, u64)> = vec![(self.pid, self.root_ticks)];
        queue.extend(self.known.iter().map(|(&pid, &ticks)| (pid, ticks)));
        let mut visited = HashSet::new();
        let mut live_known = BTreeMap::new();
        let mut rss = 0u64;
        let mut count = 0usize;
        while let Some((pid, ticks)) = queue.pop() {
            if !visited.insert(pid) {
                continue;
            }
            if !self.live(pid, ticks, &processes)? {
                continue;
            }
            let Some(bytes) = rss_bytes(pid, self.page_size)? else {
                continue;
            };
            rss = rss.saturating_add(bytes);
            count += 1;
            if pid != self.pid {
                live_known.insert(pid, ticks);
            }
            if let Some(discovered) = children.get(&pid) {
                for &child in discovered {
                    if let Some(stat) = processes.get(&child)
                        && !visited.contains(&child)
                    {
                        queue.push((child, stat.start_ticks));
                    }
                }
            }
        }
        self.known = live_known;
        Ok((rss, count))
    }

    pub(crate) fn finished(&self) -> bool {
        match read_stat(self.pid) {
            Ok(Some(stat)) => {
                stat.start_ticks != self.root_ticks || matches!(stat.state, 'Z' | 'X' | 'x')
            }
            Ok(None) => true,
            Err(_) => false,
        }
    }

    fn watch(&self) -> Vec<(u32, f64)> {
        self.known
            .iter()
            .map(|(&pid, &ticks)| (pid, self.boot_time + ticks as f64 / self.hz))
            .collect()
    }

    fn watch_with_root(&self) -> Vec<(u32, f64)> {
        let mut watch = vec![(self.pid, self.boot_time + self.root_ticks as f64 / self.hz)];
        watch.extend(self.watch());
        watch
    }

    fn descendants_live(&self) -> Result<bool, String> {
        for (&pid, &ticks) in &self.known {
            match read_stat(pid)? {
                Some(stat)
                    if stat.start_ticks == ticks && !matches!(stat.state, 'Z' | 'X' | 'x') =>
                {
                    return Ok(true);
                }
                _ => {}
            }
        }
        Ok(false)
    }

    pub(crate) fn close(&mut self) -> Result<Closed, CloseFailure> {
        let sample_error = self.sample().err();
        let _ = unsafe { libc::kill(-(self.pid as i32), libc::SIGKILL) };
        for (&pid, &ticks) in &self.known {
            if matches!(read_stat(pid), Ok(Some(stat)) if stat.start_ticks == ticks && !matches!(stat.state, 'Z' | 'X' | 'x'))
            {
                let _ = unsafe { libc::kill(pid as i32, libc::SIGKILL) };
            }
        }
        let wait_deadline = Instant::now() + Duration::from_secs(3);
        let status = loop {
            match self.child.try_wait() {
                Ok(Some(status)) => {
                    self.root_reaped = true;
                    break status;
                }
                Ok(None) if Instant::now() < wait_deadline => {
                    thread::sleep(Duration::from_millis(1))
                }
                Ok(None) => {
                    return Err(CloseFailure {
                        message: "OSError: timed out waiting for command".to_string(),
                        watch: self.watch_with_root(),
                    });
                }
                Err(error) => {
                    return Err(CloseFailure {
                        message: format!("OSError: {error}"),
                        watch: self.watch_with_root(),
                    });
                }
            }
        };
        let cleanup_deadline = Instant::now() + Duration::from_secs(2);
        loop {
            match self.descendants_live() {
                Ok(false) => break,
                Ok(true) if Instant::now() < cleanup_deadline => {
                    thread::sleep(Duration::from_millis(25));
                }
                Ok(true) => {
                    return Err(CloseFailure {
                        message: "RuntimeError: Command descendants survived cleanup".to_string(),
                        watch: self.watch(),
                    });
                }
                Err(error) => {
                    return Err(CloseFailure {
                        message: error,
                        watch: self.watch(),
                    });
                }
            }
        }
        if let Some(error) = sample_error {
            return Err(CloseFailure {
                message: error,
                watch: Vec::new(),
            });
        }
        Ok(Closed {
            returncode: Some(exit_code(status)),
        })
    }
}

fn exit_code(status: ExitStatus) -> i64 {
    if let Some(code) = status.code() {
        i64::from(code)
    } else if let Some(signal) = status.signal() {
        -i64::from(signal)
    } else {
        0
    }
}

impl Drop for Managed {
    fn drop(&mut self) {
        if self.root_reaped {
            return;
        }
        // The supervisor normally closes explicitly. This only prevents a
        // still-running command from outliving an early return.
        let _ = unsafe { libc::kill(-(self.pid as i32), libc::SIGKILL) };
        let _ = self.child.kill();
        let _ = self.child.try_wait();
    }
}
