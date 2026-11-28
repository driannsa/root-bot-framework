class ChatWatcher:
    def __init__(self, api, containers, self_id):
        self.api = api
        self.containers = dict(containers)
        self.self_id = self_id
        self.seen = set()

    def _fetch(self, container_id, limit=20):
        msgs = self.api.list_messages(
            container_id, self.containers[container_id], limit=limit
        )
        for msg in msgs:
            msg["community_id"] = self.containers[container_id]
        return msgs

    def fetch(self, container_id, limit=20):
        return self._fetch(container_id, limit)

    def prime(self):
        count = 0
        for cid in list(self.containers):
            count += self.prime_container(cid)
        return count

    def prime_container(self, container_id):
        count = 0
        for msg in self._fetch(container_id):
            self.seen.add(msg["id"])
            count += 1
        return count

    def add_container(self, container_id, community_id):
        self.containers[container_id] = community_id
        return self.prime_container(container_id)

    def remove_container(self, container_id):
        self.containers.pop(container_id, None)

    def poll(self):
        fresh = []
        for cid in list(self.containers):
            for msg in self._fetch(cid):
                if msg["id"] in self.seen:
                    continue
                self.seen.add(msg["id"])
                if msg["user_id"] == self.self_id:
                    continue
                if not msg["content"]:
                    continue
                text = msg["content"].strip()
                if not text.startswith("!") and not (len(text) == 1 and text.isdigit()):
                    continue
                fresh.append(msg)
        fresh.reverse()
        return fresh

    def send(self, container_id, text):
        return self.api.send_message(container_id, self.containers[container_id], text)

    def edit(self, container_id, message_id, text):
        return self.api.edit_message(
            container_id, self.containers[container_id], message_id, text
        )

    def pin(self, container_id, message_id):
        return self.api.pin_message(
            container_id, self.containers[container_id], message_id
        )

    def pins(self, container_id):
        return self.api.list_pins(container_id, self.containers[container_id])
