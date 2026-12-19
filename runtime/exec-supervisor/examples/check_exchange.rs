//! Offline test adapter. Reads a synthetic exchange, never runs the command.
use std::io::{self, Write};

use nahida_exec_supervisor::protocol::{Response, read_request};

fn main() -> io::Result<()> {
    let mut input = io::stdin().lock();
    let request = read_request(&mut input)?.ok_or(io::ErrorKind::UnexpectedEof)?;
    let reply: Response = serde_json::from_reader(input)?;
    let mut output = io::stdout().lock();
    serde_json::to_writer(&mut output, &request)?;
    output.write_all(b"\n")?;
    reply.write_to(output)
}
