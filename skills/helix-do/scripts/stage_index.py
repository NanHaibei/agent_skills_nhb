"""直连 FlowUs，输出供 Helix Do 检索的精简实验图。"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def read_flowus(*args):
    '''
    接受 CLI 只读参数，直连并返回已解包的响应数据。
    '''
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith('_proxy')}
    env['NO_PROXY'] = '*'
    raw = subprocess.check_output(['flowus', '--json', *args], env=env)
    result = json.loads(raw)
    if not result['ok']:
        raise ValueError('FlowUs 查询失败，请核对认证和访问权限')
    return result['data']


def all_items(fetch):
    '''
    根据传入的分页函数遍历游标，返回完整条目，拒绝重复或缺失的游标。
    '''
    cursor = None
    seen = set()
    items = []
    while True:
        data = fetch(cursor)
        items.extend(data['results'])
        if not data['has_more']:
            return items
        cursor = data.get('next_cursor')
        if not cursor or cursor in seen:
            raise ValueError('FlowUs 分页不完整')
        seen.add(cursor)


def query_stages(database_id):
    '''
    输入实验表 ID，通过临时请求文件分页查询，返回所有 Stage。
    '''
    with tempfile.TemporaryDirectory() as folder:
        body = Path(folder) / 'query.json'

        def fetch(cursor):
            '''
            按游标生成数据库查询参数，返回当前页。
            '''
            options = {'page_size': 100}
            if cursor:
                options['start_cursor'] = cursor
            body.write_text(json.dumps(options), encoding='utf-8')
            return read_flowus('database', 'query', database_id, '--body', str(body))

        return all_items(fetch)


def source_ids(page_id, field):
    '''
    输入页面 ID 与来源属性，对可能截断的关联补查完整列表，返回父节点 ID。
    '''
    if field['type'] != 'relation' or not isinstance(field['relation'], list):
        raise ValueError(f'{page_id} 的来源实验不是有效关联')
    raw = [item['id'] for item in field['relation']]
    # 与 Helix 画布一致，达到接口内联关联上限时即使缺少分页标志也补查。
    truncated = field.get('has_more') or field.get('next_cursor')
    if not truncated and len(raw) < 20:
        return raw

    def fetch(cursor):
        '''
        按属性 ID 和游标读取一页原生关联。
        '''
        args = ['page', 'property', 'get', page_id, field['id']]
        if cursor:
            args.extend(['--start-cursor', cursor])
        return read_flowus(*args)

    ids = []
    for item in all_items(fetch):
        links = item.get('relation', item)
        if isinstance(links, dict):
            links = [links]
        ids.extend(link['id'] for link in links)
    if not set(raw).issubset(ids) or (truncated and len(set(ids)) <= len(set(raw))):
        raise ValueError(f'{page_id} 的来源分页不完整')
    return ids


def plain_text(parts):
    '''
    合并富文本片段，压缩换行和制表符，返回单行索引文字。
    '''
    text = ''.join(p.get('plain_text') or p.get('text', {}).get('content', '') for p in parts)
    return ' '.join(text.split())


def index_lines(rows, compact=False, keywords=(), description='节点概览'):
    '''
    对整表记录解析来源和节点概览，按关键词并集返回行，保留稳定页面 ID。
    '''
    ids = {row['id'] for row in rows}
    lines = []
    for row in rows:
        props = row['properties']
        parents = source_ids(row['id'], props['来源实验'])
        if any(parent not in ids for parent in parents):
            raise ValueError(f"{row['id']} 有来源未在表中读到，请核实权限和关联")
        title = next(plain_text(v['title']) for v in props.values() if v['type'] == 'title')
        state = props.get('状态', {})
        status = (state.get('select') or state.get('status') or {}).get('name', '')
        summary = plain_text(props.get(description, {}).get('rich_text', []))
        searchable = ' '.join([row['id'], title, summary]).casefold()
        if keywords and not any(word.casefold() in searchable for word in keywords):
            continue
        fields = [row['id'], '←' + (','.join(parents) or '∅'), status, title]
        if summary and not compact:
            fields.append(summary)
        lines.append('\t'.join(fields))
    return lines


def main():
    '''
    解析命令行参数，输出索引或明确的读取失败原因。
    '''
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database_id')
    parser.add_argument('--compact', action='store_true', help='仅展示拓扑、状态和标题')
    parser.add_argument('--find', nargs='+', default=[], help='匹配页面 ID、标题或节点概览中的任一关键词')
    parser.add_argument('--description', default='节点概览', help='节点概览字段名（可指定旧项目的实际列名）')
    args = parser.parse_args()
    try:
        rows = query_stages(args.database_id)
        lines = index_lines(rows, args.compact, args.find, args.description)
    except (OSError, subprocess.CalledProcessError, KeyError, TypeError, ValueError, StopIteration) as exc:
        sys.exit(f'索引读取失败，请核对表结构、关联与分页：{exc}')
    if not lines:
        print('索引未命中，请核对原文和别名。' if rows else '未读取到 Stage，请核对目标表。')
    for line in lines:
        print(line)


if __name__ == '__main__':
    main()
