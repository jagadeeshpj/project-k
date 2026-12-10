"""Market Data Feed V3 fields used by the LTPC and full equity subscriptions."""

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory


def response_type():
    schema = descriptor_pb2.FileDescriptorProto(name="nexus_upstox.proto", package="nexus_upstox", syntax="proto3")
    field = descriptor_pb2.FieldDescriptorProto

    def message(name, entries, maps=(), repeated=()):
        msg = schema.message_type.add(name=name)
        for label, number, kind, target in entries:
            item = msg.field.add(name=label, number=number, type=kind)
            if target:
                item.type_name = ".nexus_upstox." + target
            if label in repeated:
                item.label = field.LABEL_REPEATED
        for label, number, kind, target in maps:
            entry_name = label.title().replace("_", "") + "Entry"
            entry = msg.nested_type.add(name=entry_name)
            entry.options.map_entry = True
            entry.field.add(name="key", number=1, type=field.TYPE_STRING)
            item = entry.field.add(name="value", number=2, type=kind)
            if target:
                item.type_name = ".nexus_upstox." + target
            msg.field.add(name=label, number=number, type=field.TYPE_MESSAGE, label=field.LABEL_REPEATED,
                          type_name=f".nexus_upstox.{name}.{entry_name}")

    message("LTPC", [("ltp", 1, field.TYPE_DOUBLE, None), ("ltt", 2, field.TYPE_INT64, None),
                     ("ltq", 3, field.TYPE_INT64, None), ("cp", 4, field.TYPE_DOUBLE, None)])
    message("Quote", [("bid_q", 1, field.TYPE_INT64, None), ("bid_p", 2, field.TYPE_DOUBLE, None),
                      ("ask_q", 3, field.TYPE_INT64, None), ("ask_p", 4, field.TYPE_DOUBLE, None)])
    message("MarketLevel", [("levels", 1, field.TYPE_MESSAGE, "Quote")], repeated=("levels",))
    message("MarketFullFeed", [("ltpc", 1, field.TYPE_MESSAGE, "LTPC"), ("market_level", 2, field.TYPE_MESSAGE, "MarketLevel"),
                               ("volume", 6, field.TYPE_INT64, None)])
    message("FullFeed", [("market", 1, field.TYPE_MESSAGE, "MarketFullFeed")])
    message("Feed", [("ltpc", 1, field.TYPE_MESSAGE, "LTPC"), ("full_feed", 2, field.TYPE_MESSAGE, "FullFeed")])
    message("MarketInfo", [], [("segment_status", 1, field.TYPE_INT32, None)])
    message("FeedResponse", [("type", 1, field.TYPE_INT32, None), ("current_ts", 3, field.TYPE_INT64, None),
                             ("market_info", 4, field.TYPE_MESSAGE, "MarketInfo")],
            [("feeds", 2, field.TYPE_MESSAGE, "Feed")])
    pool = descriptor_pool.DescriptorPool()
    pool.Add(schema)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("nexus_upstox.FeedResponse"))


FeedResponse = response_type()
