use std::io::{BufRead, BufReader, Write};
use std::process::{Command, Stdio};
use std::thread;
use std::time::Duration;

use serde_json::{Value, json};

fn request(command: &str, timeout: f64, cwd: Option<&str>) -> Value {
    json!({
        "command": command,
        "timeout": timeout,
        "cwd": cwd,
        "env": null,
        "limits": {
            "memory_bytes": 512u64 * 1024 * 1024,
            "reserve_bytes": 0,
            "interval": 0.02,
            "output_bytes": 1024,
            "max_processes": 16
        }
    })
}

fn spawn_supervisor() -> std::process::Child {
    Command::new(env!("CARGO_BIN_EXE_nahida-exec-supervisor"))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn supervisor")
}

fn exchange(request: &Value) -> Value {
    let mut child = spawn_supervisor();
    {
        let stdin = child.stdin.as_mut().expect("stdin");
        serde_json::to_writer(&mut *stdin, request).unwrap();
        stdin.write_all(b"\n").unwrap();
        stdin.flush().unwrap();
    }
    let stdout = child.stdout.take().expect("stdout");
    let mut line = String::new();
    BufReader::new(stdout).read_line(&mut line).unwrap();
    child.stdin.take();
    let status = child.wait().expect("wait supervisor");
    assert!(status.success(), "supervisor exited with {status}");
    serde_json::from_str(&line).expect("response json")
}

#[test]
fn self_check_reports_supported_platform() {
    let output = Command::new(env!("CARGO_BIN_EXE_nahida-exec-supervisor"))
        .arg("--self-check")
        .output()
        .expect("run self-check");
    assert!(output.status.success(), "{output:?}");
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(report["schema"], 1);
    assert_eq!(report["ok"], true);
    let expected = if cfg!(windows) {
        "windows"
    } else if cfg!(target_os = "linux") {
        "linux"
    } else {
        "unsupported"
    };
    assert_eq!(report["platform"], expected);
}

#[test]
fn captures_output_and_exit_code() {
    let response = exchange(&request(
        if cfg!(windows) {
            "echo synthetic & exit /b 7"
        } else {
            "echo synthetic; exit 7"
        },
        10.0,
        None,
    ));
    assert_eq!(response["started"], true);
    assert_eq!(response["cleanup_succeeded"], true);
    assert_eq!(response["returncode"], 7);
    assert_eq!(response["termination_reason"], "exit_error");
    assert!(response["stdout"].as_str().unwrap().contains("synthetic"));
}

#[test]
fn timeout_kills_the_command() {
    let command = if cfg!(windows) {
        "ping -n 20 127.0.0.1 >nul"
    } else {
        "sleep 20"
    };
    let response = exchange(&request(command, 0.3, None));
    assert_eq!(response["started"], true);
    assert_eq!(response["termination_reason"], "timeout");
    assert_eq!(response["cleanup_succeeded"], true);
}

#[test]
fn control_pipe_eof_cancels_the_command() {
    let mut child = spawn_supervisor();
    let command = if cfg!(windows) {
        "ping -n 20 127.0.0.1 >nul"
    } else {
        "sleep 20"
    };
    {
        let stdin = child.stdin.as_mut().expect("stdin");
        serde_json::to_writer(&mut *stdin, &request(command, 30.0, None)).unwrap();
        stdin.write_all(b"\n").unwrap();
        stdin.flush().unwrap();
    }
    thread::sleep(Duration::from_millis(250));
    drop(child.stdin.take());
    let mut line = String::new();
    BufReader::new(child.stdout.take().expect("stdout"))
        .read_line(&mut line)
        .unwrap();
    let status = child.wait().expect("wait supervisor");
    assert!(status.success());
    let response: Value = serde_json::from_str(&line).unwrap();
    assert_eq!(response["started"], true);
    assert_eq!(response["termination_reason"], "parent_disconnected");
    assert_eq!(response["cleanup_succeeded"], true);
}

#[test]
fn spawn_failure_is_reported_without_start() {
    let missing = std::env::temp_dir().join("nahida-missing-supervisor-directory");
    let response = exchange(&request(
        "echo must-not-run",
        5.0,
        Some(missing.to_str().unwrap()),
    ));
    assert_eq!(response["started"], false);
    assert_eq!(response["termination_reason"], "spawn_error");
    assert!(!response["error"].as_str().unwrap().is_empty());
}

#[test]
fn malformed_request_is_rejected_without_a_reply() {
    let mut child = spawn_supervisor();
    {
        let stdin = child.stdin.as_mut().expect("stdin");
        stdin.write_all(b"not json\n").unwrap();
        stdin.flush().unwrap();
    }
    let output = child.wait_with_output().unwrap();
    assert!(!output.status.success());
    assert!(output.stdout.is_empty());
    assert!(!output.stderr.is_empty());
}
