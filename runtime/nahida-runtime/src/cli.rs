//! CLI argument parsing and environment auto-discovery for `nahida-runtime`.

use std::env;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use serde::Serialize;

#[derive(Debug, Clone, PartialEq)]
pub enum Command {
    Start(StartOptions),
    SelfCheck(BootstrapOptions),
    Version,
    Help,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct BootstrapOptions {
    pub python_exe: Option<PathBuf>,
    pub repo_root: Option<PathBuf>,
    pub site_packages: Vec<PathBuf>,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct StartPayload {
    pub config_yaml: Option<String>,
    pub env_path: Option<String>,
    pub debug: bool,
    pub log_file: Option<String>,
    pub log_file_level: Option<String>,
    pub log_file_max_bytes: Option<i64>,
    pub log_file_backup_count: Option<i64>,
    pub skip_preflight: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub struct StartOptions {
    pub payload: StartPayload,
    pub bootstrap: BootstrapOptions,
    pub shutdown_timeout: Duration,
}

#[derive(Debug, Clone, PartialEq)]
pub struct ResolvedBootstrap {
    pub python_exe: Option<PathBuf>,
    pub repo_root: Option<PathBuf>,
    pub site_packages: Vec<PathBuf>,
}

impl BootstrapOptions {
    /// Resolve interpreter, repository root, and site-packages paths using
    /// explicit CLI flags first, then environment variables, then local `.venv`.
    pub fn resolve(&self) -> ResolvedBootstrap {
        let repo_root = self
            .repo_root
            .clone()
            .or_else(|| {
                env::var_os("NAHIDA_REPO_ROOT")
                    .filter(|v| !v.is_empty())
                    .map(PathBuf::from)
            })
            .or_else(detect_repo_root_from_cwd);

        let python_exe = self
            .python_exe
            .clone()
            .or_else(|| {
                env::var_os("NAHIDA_PYTHON_EXE")
                    .filter(|v| !v.is_empty())
                    .map(PathBuf::from)
            })
            .or_else(|| detect_venv_python(repo_root.as_deref()));

        let mut site_packages = self.site_packages.clone();
        if site_packages.is_empty()
            && let Some(raw) = env::var_os("NAHIDA_SITE_PACKAGES")
        {
            site_packages.extend(env::split_paths(&raw).filter(|p| !p.as_os_str().is_empty()));
        }
        if site_packages.is_empty()
            && let Some(ref py_exe) = python_exe
        {
            site_packages.extend(detect_site_packages_for_python(py_exe));
        }

        ResolvedBootstrap {
            python_exe,
            repo_root,
            site_packages,
        }
    }
}

fn detect_repo_root_from_cwd() -> Option<PathBuf> {
    let cwd = env::current_dir().ok()?;
    if cwd.join("nahida_bot").is_dir() {
        Some(cwd)
    } else {
        None
    }
}

fn detect_venv_python(repo_root: Option<&Path>) -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Some(venv) = env::var_os("VIRTUAL_ENV").filter(|v| !v.is_empty()) {
        let base = PathBuf::from(venv);
        candidates.push(venv_python_path(&base));
    }
    if let Some(root) = repo_root {
        candidates.push(venv_python_path(&root.join(".venv")));
    }
    if let Ok(cwd) = env::current_dir() {
        candidates.push(venv_python_path(&cwd.join(".venv")));
    }
    candidates.into_iter().find(|p| p.is_file())
}

fn venv_python_path(venv_dir: &Path) -> PathBuf {
    if cfg!(windows) {
        venv_dir.join("Scripts").join("python.exe")
    } else {
        venv_dir.join("bin").join("python")
    }
}

fn detect_site_packages_for_python(python_exe: &Path) -> Vec<PathBuf> {
    let Some(scripts_or_bin) = python_exe.parent() else {
        return Vec::new();
    };
    let Some(venv_root) = scripts_or_bin.parent() else {
        return Vec::new();
    };
    let mut found = Vec::new();
    let win_site = venv_root.join("Lib").join("site-packages");
    if win_site.is_dir() {
        found.push(win_site);
    }
    let unix_lib = venv_root.join("lib");
    if let Ok(entries) = std::fs::read_dir(&unix_lib) {
        for entry in entries.flatten() {
            let name = entry.file_name();
            if name.to_string_lossy().starts_with("python") {
                let candidate = entry.path().join("site-packages");
                if candidate.is_dir() {
                    found.push(candidate);
                }
            }
        }
    }
    found
}

pub fn usage() -> &'static str {
    "\
Usage:
  nahida-runtime start [OPTIONS]
  nahida-runtime --self-check [--python-exe PATH] [--repo-root PATH] [--site-packages PATH]...
  nahida-runtime version

Start options:
  -c, --config-yaml, --config PATH     Path to YAML configuration file
      --env PATH                       Path to .env file
      --debug                          Enable debug mode
      --log-file PATH                  Path to application log file
      --log-file-level LEVEL           File log level
      --log-file-max-bytes INT         Rotate log file at size in bytes
      --log-file-backup-count INT      Number of rotated backup files to keep
      --skip-preflight                 Skip pre-flight readiness checks
      --shutdown-timeout SECONDS       Graceful shutdown budget (default: 75)
      --python-exe PATH                Python interpreter path for sys.executable
      --repo-root PATH                 Repository root added to sys.path
      --site-packages PATH             Extra site-packages directory (repeatable)
"
}

fn next_value(
    flag: &str,
    inline: Option<&str>,
    iter: &mut impl Iterator<Item = String>,
) -> Result<String, String> {
    if let Some(val) = inline {
        return Ok(val.to_string());
    }
    iter.next()
        .ok_or_else(|| format!("Missing value for {flag}"))
}

fn split_flag(arg: &str) -> (&str, Option<&str>) {
    if arg.starts_with("--")
        && let Some((k, v)) = arg.split_once('=')
    {
        return (k, Some(v));
    }
    (arg, None)
}

pub fn parse_args<I>(args: I) -> Result<Command, String>
where
    I: IntoIterator<Item = String>,
{
    let mut iter = args.into_iter();
    let Some(first) = iter.next() else {
        return Ok(Command::Help);
    };

    match first.as_str() {
        "-h" | "--help" | "help" => Ok(Command::Help),
        "-V" | "--version" | "version" => Ok(Command::Version),
        "--self-check" | "self-check" => parse_self_check(iter),
        "start" => parse_start(iter),
        other => Err(format!("Unknown subcommand or flag: {other}")),
    }
}

/// Both commands must load exactly the same interpreter and search paths.
fn bootstrap_flag(
    bootstrap: &mut BootstrapOptions,
    flag: &str,
    inline: Option<&str>,
    iter: &mut impl Iterator<Item = String>,
) -> Result<(), String> {
    let mut path = || next_value(flag, inline, iter).map(PathBuf::from);
    match flag {
        "--python-exe" => bootstrap.python_exe = Some(path()?),
        "--repo-root" => bootstrap.repo_root = Some(path()?),
        "--site-packages" => bootstrap.site_packages.push(path()?),
        _ => return Err(format!("Unknown option: {flag}")),
    }
    Ok(())
}

fn parse_self_check(mut iter: impl Iterator<Item = String>) -> Result<Command, String> {
    let mut bootstrap = BootstrapOptions::default();
    while let Some(raw) = iter.next() {
        let (flag, inline) = split_flag(&raw);
        match flag {
            "-h" | "--help" => return Ok(Command::Help),
            _ => bootstrap_flag(&mut bootstrap, flag, inline, &mut iter)?,
        }
    }
    Ok(Command::SelfCheck(bootstrap))
}

fn parse_shutdown_timeout(value: &str) -> Result<Duration, String> {
    value
        .parse::<f64>()
        .ok()
        .and_then(|secs| Duration::try_from_secs_f64(secs).ok())
        // Windows Instant can hold more seconds than Unix time_t.
        .filter(|d| {
            !d.is_zero()
                && i64::try_from(d.as_secs()).is_ok()
                && Instant::now().checked_add(*d).is_some()
        })
        .ok_or_else(|| format!("--shutdown-timeout must be positive and representable: {value}"))
}

fn parse_start(mut iter: impl Iterator<Item = String>) -> Result<Command, String> {
    let mut payload = StartPayload::default();
    let mut bootstrap = BootstrapOptions::default();
    let mut shutdown_timeout = Duration::from_secs(75);

    while let Some(raw) = iter.next() {
        let (flag, inline) = split_flag(&raw);
        match flag {
            "-h" | "--help" => return Ok(Command::Help),
            "-c" | "--config" | "--config-yaml" => {
                payload.config_yaml = Some(next_value(flag, inline, &mut iter)?);
            }
            "--env" => {
                payload.env_path = Some(next_value(flag, inline, &mut iter)?);
            }
            "--debug" | "--no-debug" | "--skip-preflight" if inline.is_some() => {
                return Err(format!("{flag} takes no value"));
            }
            "--debug" => payload.debug = true,
            "--no-debug" => payload.debug = false,
            "--log-file" => {
                payload.log_file = Some(next_value(flag, inline, &mut iter)?);
            }
            "--log-file-level" => {
                payload.log_file_level = Some(next_value(flag, inline, &mut iter)?);
            }
            "--log-file-max-bytes" | "--log-file-backup-count" => {
                let raw_val = next_value(flag, inline, &mut iter)?;
                let parsed: i64 = raw_val
                    .parse()
                    .map_err(|_| format!("Invalid integer for {flag}: {raw_val}"))?;
                if flag == "--log-file-max-bytes" {
                    payload.log_file_max_bytes = Some(parsed);
                } else {
                    payload.log_file_backup_count = Some(parsed);
                }
            }
            "--skip-preflight" => payload.skip_preflight = true,
            "--shutdown-timeout" => {
                shutdown_timeout = parse_shutdown_timeout(&next_value(flag, inline, &mut iter)?)?;
            }
            _ => bootstrap_flag(&mut bootstrap, flag, inline, &mut iter)?,
        }
    }

    Ok(Command::Start(StartOptions {
        payload,
        bootstrap,
        shutdown_timeout,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn vec_s(items: &[&str]) -> Vec<String> {
        items.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn parses_start_with_all_options() {
        let cmd = parse_args(vec_s(&[
            "start",
            "--config-yaml=./config-run.yaml",
            "--env",
            ".env.prod",
            "--debug",
            "--log-file",
            "logs/bot.log",
            "--log-file-level",
            "INFO",
            "--log-file-max-bytes",
            "1048576",
            "--log-file-backup-count=5",
            "--skip-preflight",
            "--shutdown-timeout",
            "45.5",
            "--python-exe",
            "/venv/bin/python",
            "--repo-root",
            "/repo",
            "--site-packages",
            "/venv/site-packages",
        ]))
        .expect("should parse");

        match cmd {
            Command::Start(opts) => {
                assert_eq!(
                    opts.payload.config_yaml.as_deref(),
                    Some("./config-run.yaml")
                );
                assert_eq!(opts.payload.env_path.as_deref(), Some(".env.prod"));
                assert!(opts.payload.debug);
                assert_eq!(opts.payload.log_file.as_deref(), Some("logs/bot.log"));
                assert_eq!(opts.payload.log_file_level.as_deref(), Some("INFO"));
                assert_eq!(opts.payload.log_file_max_bytes, Some(1_048_576));
                assert_eq!(opts.payload.log_file_backup_count, Some(5));
                assert!(opts.payload.skip_preflight);
                assert_eq!(opts.shutdown_timeout, Duration::from_millis(45_500));
                assert_eq!(
                    opts.bootstrap.python_exe,
                    Some(PathBuf::from("/venv/bin/python"))
                );
                assert_eq!(opts.bootstrap.repo_root, Some(PathBuf::from("/repo")));
                assert_eq!(
                    opts.bootstrap.site_packages,
                    vec![PathBuf::from("/venv/site-packages")]
                );
            }
            other => panic!("unexpected command: {other:?}"),
        }
    }

    #[test]
    fn parses_self_check() {
        let sc = parse_args(vec_s(&["--self-check", "--python-exe=/py"])).expect("self-check");
        assert!(matches!(sc, Command::SelfCheck(_)));
    }

    #[test]
    fn rejects_values_on_switches_instead_of_skipping_preflight() {
        for option in ["--skip-preflight=false", "--debug=0", "--no-debug=1"] {
            assert!(parse_args(vec_s(&["start", option])).is_err());
        }
    }

    #[test]
    fn rejects_invalid_or_unrepresentable_shutdown_deadlines() {
        for value in ["0", "-1", "1e-20", "NaN", "inf", "-inf", "1e19", "1e300"] {
            let err = parse_args(vec_s(&["start", "--shutdown-timeout", value])).expect_err(value);
            assert!(err.contains("--shutdown-timeout"), "{value}: {err}");
        }
    }
}
