"""Read a BaoStock result without accepting a silently truncated page."""


def read_complete_rows(result):
    from baostock.common.contants import BAOSTOCK_PER_PAGE_COUNT

    rows = []
    while result.error_code == '0' and result.next():
        rows.append(result.get_row_data())
    if result.error_code != '0':
        raise RuntimeError(f'BaoStock 查询失败：{result.error_msg}')
    # Ordinary history queries use 500-row pages.  An empty server response
    # can leave a full exhausted page in ``data`` without updating the error
    # code, so an exact/full ordinary page remains untrusted. BaoStock 0.9.4's
    # query_daily_history_k_AStock is deliberately different: it declares a
    # 20,000-row single page and ResultData.next() treats a page larger than
    # 500 as terminal. Accept only that explicit oversized single-page form;
    # the caller still validates full-market coverage and fields.
    try:
        declared_page_size = int(result.per_page_count)
    except (AttributeError, TypeError, ValueError):
        declared_page_size = BAOSTOCK_PER_PAGE_COUNT
    oversized_single_page = (len(result.data) > BAOSTOCK_PER_PAGE_COUNT and
                              declared_page_size > BAOSTOCK_PER_PAGE_COUNT and
                              len(result.data) <= declared_page_size)
    if len(result.data) >= BAOSTOCK_PER_PAGE_COUNT and not oversized_single_page:
        raise RuntimeError('BaoStock 分页未确认完成，拒绝返回部分数据')
    return rows
