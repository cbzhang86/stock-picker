"""Read a BaoStock result without accepting a silently truncated page."""


def read_complete_rows(result):
    from baostock.common.contants import BAOSTOCK_PER_PAGE_COUNT

    rows = []
    while result.error_code == '0' and result.next():
        rows.append(result.get_row_data())
    if result.error_code != '0':
        raise RuntimeError(f'BaoStock 查询失败：{result.error_msg}')
    # BaoStock 0.9.2 asks for another page once a full page is consumed.
    # An empty server response leaves the exhausted page in result.data and
    # does not update error_code. A successful terminal page is short or empty.
    if len(result.data) >= BAOSTOCK_PER_PAGE_COUNT:
        raise RuntimeError('BaoStock 分页未确认完成，拒绝返回部分数据')
    return rows
