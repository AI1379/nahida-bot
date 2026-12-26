//! OS-enforced exclusive instance lock preventing duplicate bot instances.
//!
//! Uses `std::fs::File::try_lock()` (`LockFileEx` on Windows, `flock` on Unix),
//! which matches Python's `nahida_bot.core.instance_lock` so Rust and Python
//! entrypoints mutually exclude each other on the same database path and the OS
//! automatically releases the lock on crash (`SIGKILL` / power loss).

use std::fmt;
use std::fs::{self, File, OpenOptions, TryLockError};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};

#[derive(Debug)]
pub enum LockError {
    AlreadyLocked {
        lock_path: PathBuf,
        holder: String,
    },
    Io {
        lock_path: PathBuf,
        source: std::io::Error,
    },
}

impl fmt::Display for LockError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            LockError::AlreadyLocked { lock_path, holder } => {
                if holder.is_empty() {
                    write!(
                        f,
                        "Another Nahida instance already holds the instance lock: {}",
                        lock_path.display()
                    )
                } else {
                    write!(
                        f,
                        "Another Nahida instance already holds the instance lock ({}): {}",
                        lock_path.display(),
                        holder
                    )
                }
            }
            LockError::Io { lock_path, source } => {
                write!(
                    f,
                    "Failed to acquire instance lock {}: {}",
                    lock_path.display(),
                    source
                )
            }
        }
    }
}

pub fn lock_path_for_db(db_path: &Path) -> PathBuf {
    let mut os = db_path.as_os_str().to_os_string();
    os.push(".instance.lock");
    PathBuf::from(os)
}

pub struct InstanceLock {
    file: File,
    #[cfg(test)]
    path: PathBuf,
}

impl InstanceLock {
    pub fn acquire(db_path: &Path) -> Result<Self, LockError> {
        let lock_path = lock_path_for_db(db_path);
        if let Some(parent) = lock_path.parent()
            && !parent.as_os_str().is_empty()
        {
            fs::create_dir_all(parent).map_err(|source| LockError::Io {
                lock_path: lock_path.clone(),
                source,
            })?;
        }

        // Never truncate before locking, otherwise a blocked contender would
        // clobber the active holder's diagnostic metadata.
        let mut file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(&lock_path)
            .map_err(|source| LockError::Io {
                lock_path: lock_path.clone(),
                source,
            })?;

        match file.try_lock() {
            Ok(()) => {}
            Err(TryLockError::WouldBlock) => {
                let mut holder = String::new();
                // On Windows, reading a byte-range locked file can fail with
                // ERROR_LOCK_VIOLATION; treat that as best-effort metadata.
                if file.take(4096).read_to_string(&mut holder).is_err() {
                    holder.clear();
                }
                return Err(LockError::AlreadyLocked {
                    lock_path,
                    holder: holder.trim().to_string(),
                });
            }
            Err(TryLockError::Error(source)) => {
                return Err(LockError::Io { lock_path, source });
            }
        }

        let payload = serde_json::json!({
            "pid": std::process::id(),
            "host": "rust-embedded",
            "db_path": db_path.to_string_lossy(),
        });
        // The fresh handle is still at offset zero. Match Python's failure
        // behavior rather than exposing stale ownership on a write error.
        file.set_len(0)
            .and_then(|()| writeln!(file, "{payload}"))
            .map_err(|source| LockError::Io {
                lock_path: lock_path.clone(),
                source,
            })?;

        Ok(Self {
            file,
            #[cfg(test)]
            path: lock_path,
        })
    }

    #[cfg(test)]
    pub fn path(&self) -> &Path {
        &self.path
    }
}

impl Drop for InstanceLock {
    fn drop(&mut self) {
        let _ = self.file.unlock();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn unique_temp_db(tag: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        std::env::temp_dir().join(format!(
            "nahida-m3-lock-{tag}-{}-{nanos}.db",
            std::process::id()
        ))
    }

    #[test]
    fn exclusive_lock_blocks_second_holder_until_dropped() {
        let db = unique_temp_db("basic");
        let lock1 = InstanceLock::acquire(&db).expect("first lock should succeed");
        let lock_file = lock1.path().to_path_buf();

        let err = InstanceLock::acquire(&db)
            .err()
            .expect("second lock must fail while first is held");
        assert!(matches!(err, LockError::AlreadyLocked { .. }));

        drop(lock1);

        let lock2 = InstanceLock::acquire(&db).expect("lock should succeed after drop");
        drop(lock2);
        let _ = fs::remove_file(lock_file);
    }
}
