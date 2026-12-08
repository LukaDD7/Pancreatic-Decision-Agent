"""Format already permitted source text for a model without changing its words."""

GAP = "\n〔原文区段不连续〕\n"
UNKNOWN_TIME = "未知"


def render_time(decision_time):
    return f"决策时间：{decision_time['original']}（时间精度：{decision_time['precision']}）"


def render_document(source, kind, observed_at, passages):
    heading = f"{source}\n{kind or '文书类型未知'}｜临床观察时间：{observed_at or UNKNOWN_TIME}"
    return heading + "\n" + GAP.join(passages)
