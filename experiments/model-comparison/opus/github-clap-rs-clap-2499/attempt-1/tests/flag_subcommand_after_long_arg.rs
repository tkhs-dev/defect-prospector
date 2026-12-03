use clap::{App, AppSettings, Arg};

fn build_app() -> App<'static> {
    App::new("pacaptr")
        .setting(AppSettings::SubcommandRequiredElseHelp)
        .subcommand(
            App::new("sync")
                .short_flag('S')
                .long_flag("sync")
                .arg(Arg::new("info").long("info").short('i'))
                .arg(Arg::new("package").multiple(true).takes_value(true)),
        )
        .arg(
            Arg::new("pm")
                .long("pm")
                .multiple(false)
                .takes_value(true)
                .global(true),
        )
}

fn check(args: &[&str]) {
    let matches = build_app().get_matches_from(args);
    assert_eq!(Some("mockpm"), matches.value_of("pm"));
    let sync = matches
        .subcommand_matches("sync")
        .expect("sync subcommand should match");
    assert!(sync.is_present("info"), "args: {:?}", args);
    let packages: Vec<_> = sync.values_of("package").unwrap().collect();
    assert_eq!(packages, vec!["docker"], "args: {:?}", args);
}

#[test]
fn flag_subcommand_short_after_long_arg_with_grouped_flags() {
    check(&["pacaptr", "--pm", "mockpm", "-Si", "docker"]);
    check(&["pacaptr", "--pm=mockpm", "-Si", "docker"]);
    check(&["pacaptr", "-Si", "--pm", "mockpm", "docker"]);
}
