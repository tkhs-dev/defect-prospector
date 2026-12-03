use std::env;
use std::process::Command;

use clap::{App, Arg};

const CHILD_ENV: &str = "CLAP_PRINT_HELP_CHILD_TEST";
const TEST_NAME: &str = "print_help_matches_short_help";

fn build_app() -> App<'static> {
    App::new("claptest").arg(Arg::with_name("app").required(false))
}

// `print_help()` writes to stdout, which can't be captured in-process, so the test
// re-invokes itself as a child process (with CHILD_ENV set) that calls `print_help()`
// and the parent compares the child's stdout against the expected short help.
#[test]
fn print_help_matches_short_help() {
    if env::var(CHILD_ENV).is_ok() {
        build_app().print_help().unwrap();
        return;
    }

    let mut expected = Vec::new();
    build_app().write_help(&mut expected).unwrap();
    let expected = String::from_utf8(expected).unwrap();

    let output = Command::new(env::current_exe().unwrap())
        .env(CHILD_ENV, "1")
        .args(&["--exact", TEST_NAME, "--nocapture", "--test-threads=1"])
        .output()
        .unwrap();
    assert!(output.status.success(), "child test failed: {:?}", output);

    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        stdout.contains(&expected),
        "print_help() output does not match short help.\nexpected:\n{}\nactual stdout:\n{}",
        expected,
        stdout
    );
}
