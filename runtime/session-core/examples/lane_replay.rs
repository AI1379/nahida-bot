//! Offline ordering oracle for synthetic SessionLane traces. No bot initialization.
use nahida_session_core::{
    Coordinator, Input, Mode, Outcome, OwnerId, Phase, RequestId, SessionId,
};
use serde::Deserialize;
use std::collections::HashMap;
use std::io::{self, Read};

#[derive(Debug, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Step {
    Submit {
        task: u64,
        owner: u64,
        proactive: bool,
    },
    Take,
    Park,
    Resume {
        task: u64,
    },
    Cancel {
        task: u64,
    },
    Done,
}

fn main() -> Result<(), String> {
    let mut bytes = Vec::new();
    io::stdin()
        .take(1_048_577)
        .read_to_end(&mut bytes)
        .map_err(|e| e.to_string())?;
    if bytes.len() > 1_048_576 {
        return Err("trace too large".into());
    }
    let steps: Vec<Step> = serde_json::from_slice(&bytes).map_err(|e| e.to_string())?;
    let mut host = Coordinator::new(1, 1, 1024);
    let id = host.open(SessionId(1), Mode::Sliced).unwrap();
    let lane = host.lane(id).unwrap();
    let mut tasks = HashMap::new();
    let mut waiting = HashMap::new();
    let mut held = None;
    let mut order = Vec::new();
    for (i, step) in steps.into_iter().enumerate() {
        let invalid = || format!("invalid transition at step {i}: {step:?}");
        match step {
            Step::Submit {
                task,
                owner,
                proactive,
            } => {
                if tasks.contains_key(&task) {
                    return Err(invalid());
                }
                let key = lane
                    .submit(Input {
                        owner: OwnerId(owner),
                        requests: vec![RequestId(task)],
                        proactive,
                        deadline: u64::MAX,
                    })
                    .map_err(|_| invalid())?;
                tasks.insert(task, key);
            }
            Step::Take => {
                held = lane.grant().map_err(|_| invalid())?;
                order.push(held.map(|s| lane.input(s.task()).unwrap().requests[0].0));
            }
            Step::Park => {
                let slice = held.take().ok_or_else(invalid)?;
                let task = lane.input(slice.task()).unwrap().requests[0].0;
                waiting.insert(task, lane.park(slice, &[1]).map_err(|_| invalid())?);
            }
            Step::Resume { task } => {
                let batch = waiting.remove(&task).ok_or_else(invalid)?;
                lane.receipt(batch, 1).map_err(|_| invalid())?;
            }
            Step::Cancel { task } => {
                let key = *tasks.get(&task).ok_or_else(invalid)?;
                if lane.phase(key) != Ok(Phase::Ready) {
                    return Err(invalid());
                }
                lane.request_stop(key).map_err(|_| invalid())?;
                lane.committed(key).map_err(|_| invalid())?;
            }
            Step::Done => {
                let slice = held.take().ok_or_else(invalid)?;
                lane.finish(slice, Outcome::Completed)
                    .map_err(|_| invalid())?;
                lane.committed(slice.task()).map_err(|_| invalid())?;
            }
        }
    }
    host.close(id).map_err(|_| "trace did not drain")?;
    println!("{}", serde_json::to_string(&order).unwrap());
    Ok(())
}
