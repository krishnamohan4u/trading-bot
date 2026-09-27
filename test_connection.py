import threading
from ibapi.client import EClient
from ibapi.wrapper import EWrapper

HOST = "127.0.0.1"
PORT = 4002
CLIENT_ID = 101


class ReadOnlyConnection(EWrapper, EClient):
    def __init__(self):
        EClient.__init__(self, self)
        self.connected_event = threading.Event()
        self.accounts_event = threading.Event()
        self.accounts = []

    def nextValidId(self, orderId):
        print("Connected to IB Gateway.")
        self.connected_event.set()
        self.reqManagedAccts()

    def managedAccounts(self, accountsList):
        self.accounts = [a.strip() for a in accountsList.split(",") if a.strip()]
        if self.accounts:
            masked = [f"{a[:2]}***{a[-2:]}" if len(a) > 4 else "***" for a in self.accounts]
            print("Paper account access confirmed:", ", ".join(masked))
        else:
            print("Connected, but no managed accounts were returned.")
        self.accounts_event.set()

    def error(self, reqId, errorCode, errorString, advancedOrderRejectJson=""):
        if errorCode not in {2104, 2106, 2158}:
            print(f"IBKR message [{errorCode}]: {errorString}")


app = ReadOnlyConnection()
app.connect(HOST, PORT, clientId=CLIENT_ID)

api_thread = threading.Thread(target=app.run, daemon=True)
api_thread.start()

if not app.connected_event.wait(10):
    print("Connection failed: no response from Gateway within 10 seconds.")
elif not app.accounts_event.wait(10):
    print("Connected, but account information did not arrive within 10 seconds.")

app.disconnect()
print("Disconnected.")
