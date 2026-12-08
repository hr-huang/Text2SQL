"""Metric definitions backed by the ecommerce demo schema and seed script."""

METRICS = {
    "销量": {
        "terms": ("销量", "售出件数", "销售数量"),
        "definition": "明细销量是 SUM(order_details.quantity)。按订单归属统计时间时连接 orders.order_date。"
                      "订单状态、取消及退货处理以提问的明确口径为准；未指定时按原始订单明细统计。",
    },
    "销售额": {
        "terms": ("销售额", "成交金额", "营收", "GMV"),
        "definition": "折后明细金额使用 SUM(order_details.unit_price * quantity * (1 - discount))；"
                      "明确要求折前时使用 SUM(unit_price * quantity)。订单级折后合计可用 orders.total_amount。"
                      "混合订单明细与支付记录时先按订单聚合。退款与到账金额需单独指定。",
    },
    "退货率": {
        "terms": ("退货率", "退单率"),
        "definition": "订单退货率以有退货记录的去重订单数除以同范围内去重订单数。"
                      "returns 以 order_id 关联 orders，空分母用 NULLIF。"
                      "每单退货记录数使用 COUNT(DISTINCT returns.return_id) 除以同范围内订单数。"
                      "合成退货记录和商品退货明细独立生成，商品件数退货率需要确认数据质量及统计范围。",
    },
    "支付订单数与实付金额": {
        "terms": ("支付方式", "付款方式", "支付金额", "付款金额", "实付", "成功支付", "支付记录"),
        "definition": "按支付方式统计用 payments.pay_method 分组，同一订单可能有多笔支付记录。"
                      "订单数使用 COUNT(DISTINCT payments.order_id)，支付记录条数使用 COUNT(*)。"
                      "成功支付或实付金额用 payments.status = '成功' 过滤，再对 payments.amount 求和。"
                      "失败、退款和全部支付尝试由题目指定范围。",
    },
}


def metric_hints(question: str) -> list[str]:
    normalized = question.casefold()
    return [
        f"{name}：{metric['definition']}" for name, metric in METRICS.items()
        if any(term.casefold() in normalized for term in metric["terms"])
    ]
