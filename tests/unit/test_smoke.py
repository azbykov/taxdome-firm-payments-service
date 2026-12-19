def test_import_app():
    import app

    assert app.__name__ == "app"
