//! Facts returned to the host. Only a validated supervisor reply can prove
//! that a dispatched command did not start. Cancellation is a separate signal.
use nahida_exec_supervisor::protocol::{Response, TerminationReason as Reason};
use serde::Serialize;

#[derive(Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Outcome {
    Deferred,
    Rejected,
    Succeeded,
    Failed,
    Indeterminate,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Proof {
    Local,
    Dispatched,
    NotStarted,
    Started,
    Succeeded,
    Failed,
}

#[derive(Serialize)]
pub struct Report {
    pub proof: Proof,
    pub outcome: Outcome,
    pub reply: Option<Response>,
    pub reason: &'static str,
    pub error: String,
    pub queue_wait_seconds: f64,
    pub execution_timeout_seconds: Option<f64>,
    pub quarantine: bool,
}

impl Report {
    pub(crate) fn local(reason: &'static str, error: impl Into<String>) -> Self {
        Self {
            proof: Proof::Local,
            outcome: match reason {
                "queue_full"
                | "queue_timeout"
                | "host_memory_pressure"
                | "execution_unavailable" => Outcome::Deferred,
                "request_too_large" | "spawn_error" => Outcome::Rejected,
                _ => Outcome::Indeterminate,
            },
            reply: None,
            reason,
            error: error.into(),
            queue_wait_seconds: 0.0,
            execution_timeout_seconds: None,
            quarantine: false,
        }
    }

    pub(crate) fn lost(error: impl Into<String>) -> Self {
        Self {
            proof: Proof::Dispatched,
            quarantine: true,
            ..Self::local("supervisor_error", error)
        }
    }

    pub(crate) fn decode(raw: &[u8]) -> Self {
        let Ok(mut reply) = serde_json::from_slice::<Response>(raw) else {
            return Self::lost("Invalid supervisor response");
        };
        if reply
            .cleanup_watch
            .iter()
            .any(|(_, t)| !t.is_finite() || *t <= 0.0)
            || (reply.cleanup_succeeded && !reply.cleanup_watch.is_empty())
        {
            return Self::lost("Invalid cleanup evidence");
        }
        if reply.termination_reason == Reason::CleanupFailed {
            reply.cleanup_succeeded = false;
        }
        let mut proof = if reply.started {
            Proof::Started
        } else {
            Proof::Dispatched
        };
        let mut outcome = Outcome::Indeterminate;
        if reply.cleanup_succeeded {
            use Reason::*;
            (proof, outcome) = match (reply.started, reply.returncode, reply.termination_reason) {
                (false, None, HostMemoryPressure) => (Proof::NotStarted, Outcome::Deferred),
                (false, None, SpawnError) => (Proof::NotStarted, Outcome::Rejected),
                (false, None, ParentDisconnected) => (Proof::NotStarted, Outcome::Indeterminate),
                (true, Some(0), Completed | Timeout) => {
                    reply.termination_reason = Completed;
                    (Proof::Succeeded, Outcome::Succeeded)
                }
                (
                    true,
                    Some(code),
                    ExitError | Timeout | MemoryLimitExceeded | ProcessLimitExceeded
                    | HostMemoryPressure,
                ) if code != 0 => (Proof::Failed, Outcome::Failed),
                (true, _, ParentDisconnected | SupervisorError) => {
                    (Proof::Started, Outcome::Indeterminate)
                }
                _ => return Self::lost("Contradictory supervisor evidence"),
            };
        }
        Self {
            proof,
            outcome,
            quarantine: !reply.cleanup_succeeded,
            reply: Some(reply),
            ..Self::local("", "")
        }
    }

    pub(crate) fn watch(&self) -> Vec<(u32, f64)> {
        self.reply
            .iter()
            .flat_map(|reply| &reply.cleanup_watch)
            .map(|(pid, created)| (pid.get(), *created))
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{Value, json};

    #[test]
    fn replay_shared_m1_fixtures_and_conflicts() {
        let cases: Value = serde_json::from_str(include_str!(
            "../../../tests/fixtures/runtime/exec_supervisor_v1.json"
        ))
        .unwrap();
        for case in cases["responses"].as_array().unwrap() {
            let report = Report::decode(case["reply"].to_string().as_bytes());
            assert_eq!(json!(report.outcome), case["outcome"]);
        }
        for raw in [b"".as_slice(), b"{", b"{}", b"null"] {
            let report = Report::decode(raw);
            assert!(report.quarantine);
            assert_eq!(report.proof, Proof::Dispatched);
        }
        let mut ok = cases["responses"][0]["reply"].clone();
        ok["termination_reason"] = json!("timeout");
        let report = Report::decode(ok.to_string().as_bytes());
        assert_eq!(report.proof, Proof::Succeeded);
        assert_eq!(report.reply.unwrap().termination_reason, Reason::Completed);
        ok["started"] = json!(false);
        assert!(Report::decode(ok.to_string().as_bytes()).quarantine);
    }
}
