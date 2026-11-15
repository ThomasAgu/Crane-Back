import unittest

from api.schemas.alert import CustomAlert


class CustomAlertSchemaTests(unittest.TestCase):
    def test_missing_actions_default_to_do_nothing(self):
        alert = CustomAlert(
            alert="ServiceDown",
            expr="up == 0",
            for_time="5s",
            severity="warning",
            summary="Service down",
            description="A service is down",
        )

        self.assertEqual(alert.firing_action, "do_nothing")
        self.assertEqual(alert.resolved_action, "do_nothing")

    def test_empty_actions_default_to_do_nothing(self):
        alert = CustomAlert(
            alert="ServiceDown",
            expr="up == 0",
            for_time="5s",
            severity="warning",
            summary="Service down",
            description="A service is down",
            firing_action="",
            resolved_action="   ",
        )

        self.assertEqual(alert.firing_action, "do_nothing")
        self.assertEqual(alert.resolved_action, "do_nothing")
        self.assertIn("firing_action", alert.model_fields_set)
        self.assertIn("resolved_action", alert.model_fields_set)

    def test_explicit_actions_are_preserved(self):
        alert = CustomAlert(
            alert="ServiceDown",
            expr="up == 0",
            for_time="5s",
            severity="warning",
            summary="Service down",
            description="A service is down",
            firing_action="start_app",
            resolved_action="do_nothing",
        )

        self.assertEqual(alert.firing_action, "start_app")
        self.assertEqual(alert.resolved_action, "do_nothing")

    def test_global_alert_override_is_optional_and_normalized(self):
        alert = CustomAlert(
            alert="ServiceDownCustom",
            expr="up == 0",
            for_time="5s",
            severity="warning",
            summary="Service down",
            description="A service is down",
            overrides_global_alert="  service_down  ",
        )
        no_override = CustomAlert(
            alert="OtherAlert",
            expr="up == 0",
            for_time="5s",
            severity="warning",
            summary="Service down",
            description="A service is down",
            overrides_global_alert=" ",
        )

        self.assertEqual(alert.overrides_global_alert, "service_down")
        self.assertIsNone(no_override.overrides_global_alert)


if __name__ == "__main__":
    unittest.main()
