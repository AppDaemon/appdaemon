from appdaemon.adapi import ADAPI
from appdaemon.adbase import ADBase


class BaseHelloWorld(ADBase):
    def initialize(self):
        pass


class HelloWorld(ADAPI):
    def initialize(self):
        self.log("Hello from AppDaemon")
        self.log("You are now ready to run Apps!")
        self.log(f"My kwarg: {self.args.get('my_kwarg', 'not set')}")


class NamespacedHelloWorld(HelloWorld):
    def initialize(self):
        self.namespace = self.args.get("plugin_namespace", "unrelated")
        super().initialize()


class RescopedOnTerminateHelloWorld(NamespacedHelloWorld):
    def terminate(self):
        self.namespace = self.args.get("terminate_namespace", "default")
