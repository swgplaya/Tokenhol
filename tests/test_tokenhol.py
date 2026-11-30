from tokenhol import __version__, main


def test_version():
    assert __version__ == "0.1.0"


def test_main(capsys):
    main()
    output = capsys.readouterr().out
    assert "Tokenhol" in output
