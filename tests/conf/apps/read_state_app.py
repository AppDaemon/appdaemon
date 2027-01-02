from appdaemon.adapi import ADAPI


class ReadState(ADAPI):
    """Records the state of an entity each time the app starts."""

    def initialize(self):
        state = self.get_state(self.args["entity"])
        vars(self.AD).setdefault("startup_states", []).append(state)
