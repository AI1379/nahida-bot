use std::io::{BufRead, Cursor};

use nahida_exec_supervisor::protocol::{MAX_REQUEST_BYTES, Response, read_request};
use nahida_exec_supervisor::{Sample, stop_reason};
use serde::Deserialize;
use serde_json::{Value, json};

fn cases() -> Value {
    let cases: Value = serde_json::from_str(include_str!(
        "../../../tests/fixtures/runtime/exec_supervisor_v1.json"
    ))
    .unwrap();
    assert_eq!(cases["schema"], 1);
    cases
}

fn line(request: &Value) -> Vec<u8> {
    let mut bytes = serde_json::to_vec(request).unwrap();
    bytes.push(b'\n');
    bytes
}

#[test]
fn reads_one_request_and_preserves_control_pipe() {
    let mut request = cases()["request"].take();
    for _ in 0..2 {
        let mut bytes = line(&request);
        bytes.extend_from_slice(b"cancel");
        let mut reader = Cursor::new(bytes);
        let decoded = read_request(&mut reader).unwrap().unwrap();
        assert_eq!(serde_json::to_value(decoded).unwrap(), request);
        assert_eq!(reader.fill_buf().unwrap(), b"cancel");
        request["cwd"] = Value::Null;
        request["env"] = Value::Null;
    }
    assert!(read_request(&mut &b""[..]).unwrap().is_none());
}

#[test]
fn requires_newline_within_the_byte_limit() {
    let mut bytes = serde_json::to_vec(&cases()["request"]).unwrap();
    assert!(read_request(&mut bytes.as_slice()).is_err());
    bytes.resize(MAX_REQUEST_BYTES as usize - 1, b' ');
    bytes.push(b'\n');
    assert!(read_request(&mut bytes.as_slice()).unwrap().is_some());
    bytes.insert(0, b' ');
    let mut reader = Cursor::new(bytes);
    assert!(read_request(&mut reader).is_err());
    assert_eq!(reader.position(), MAX_REQUEST_BYTES);
}

#[test]
fn missing_environment_or_cwd_cannot_enable_inheritance() {
    for key in ["env", "cwd"] {
        let mut request = cases()["request"].take();
        request.as_object_mut().unwrap().remove(key);
        assert!(
            read_request(&mut line(&request).as_slice()).is_err(),
            "{key}"
        );
    }
}

#[test]
fn rejects_invalid_limits_before_launch() {
    for (pointer, value) in [
        ("/timeout", json!(0)),
        ("/limits/interval", json!(0.001)),
        ("/limits/output_bytes", json!(-1)),
        ("/limits/max_processes", json!(0)),
        ("/limits/memory_bytes", json!(0)),
    ] {
        let mut request = cases()["request"].take();
        *request.pointer_mut(pointer).unwrap() = value;
        assert!(
            read_request(&mut line(&request).as_slice()).is_err(),
            "{pointer}"
        );
    }
}

#[test]
fn replies_preserve_process_identity_and_escape_output() {
    let cases = cases();
    let responses = cases["responses"].as_array().unwrap();
    assert_eq!(responses.len(), 11);
    for case in responses {
        let original = &case["reply"];
        let reply: Response = serde_json::from_value(original.clone()).unwrap();
        let mut bytes = Vec::new();
        reply.write_to(&mut bytes).unwrap();
        assert!(bytes.ends_with(b"\n"));
        assert_eq!(bytes.iter().filter(|&&b| b == b'\n').count(), 1);
        assert_eq!(&serde_json::from_slice::<Value>(&bytes).unwrap(), original);
    }
}

#[derive(Deserialize)]
struct Poll {
    disconnected: bool,
    rss: u64,
    count: usize,
    available: u64,
    now: u64,
    finished: bool,
    reason: Value,
}

#[test]
fn poll_precedence_matches_python_at_boundaries() {
    let cases = cases();
    let request = read_request(&mut line(&cases["request"]).as_slice())
        .unwrap()
        .unwrap();
    let deadline = cases["deadline"].as_u64().unwrap();
    let polls: Vec<Poll> = serde_json::from_value(cases["polls"].clone()).unwrap();
    assert_eq!(polls.len(), 7);
    for poll in polls {
        let sample = Sample {
            parent_disconnected: poll.disconnected,
            rss_bytes: poll.rss,
            process_count: poll.count,
            available_bytes: poll.available,
            deadline_reached: poll.now >= deadline,
            finished: poll.finished,
        };
        let actual = stop_reason(&request.limits, sample);
        assert_eq!(json!(actual), poll.reason, "{sample:?}");
    }
}
