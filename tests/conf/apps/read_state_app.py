from appdaemon.adapi import ADAPI


class ReadState(ADAPI):
    """Logs the state of an entity as the app starts."""

    def initialize(self):
        self.log(f"State at startup: {self.get_state(self.args['entity'])}")
