from custom_components.docker_apps.config_flow import count_in_title


def test__count_in_title_should_keep_a_renamed_title():
    assert count_in_title("CasaOS (182 apps)", 190) == "CasaOS (190 apps)"
    assert count_in_title("My store", 190) == "My store"
