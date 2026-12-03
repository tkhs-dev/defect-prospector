use crate::common;

#[test]
fn optional_value_is_rendered_in_brackets() {
    let cmd = common::optional_value("my-app");
    let mut buf = vec![];
    clap_mangen::Man::new(cmd).render(&mut buf).unwrap();
    let rendered = String::from_utf8(buf).unwrap();

    assert!(
        rendered.contains("\\fB\\-\\-config\\fR [\\fI<FILE>\\fR]"),
        "optional value should render as `[<FILE>]`, got:\n{rendered}"
    );
}
