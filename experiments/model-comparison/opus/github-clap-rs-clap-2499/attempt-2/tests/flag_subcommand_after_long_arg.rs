use clap::{App, AppSettings, Arg};

#[test]
fn flag_subcommand_short_with_args_after_long_arg() {
    let app = App::new("pacaptr")
        .setting(AppSettings::SubcommandRequiredElseHelp)
        .subcommand(
            App::new("sync")
                .short_flag('S')
                .long_flag("sync")
                .arg(Arg::new("info").long("info").short('i'))
                .arg(
                    Arg::new("package")
                        .multiple(true)
                        .takes_value(true),
                ),
        )
        .arg(
            Arg::new("pm")
                .long("pm")
                .multiple(false)
                .takes_value(true)
                .global(true),
        );

    let matches = app
        .try_get_matches_from(vec!["pacaptr", "--pm", "mockpm", "-Si", "docker"])
        .unwrap();

    assert_eq!(Some("mockpm"), matches.value_of("pm"));
    match matches.subcommand() {
        Some(("sync", sync_matches)) => {
            assert!(sync_matches.is_present("info"));
            let packages: Vec<_> = sync_matches.values_of("package").unwrap().collect();
            assert_eq!(packages, vec!["docker"]);
        }
        _ => panic!("expected sync subcommand"),
    }
}
