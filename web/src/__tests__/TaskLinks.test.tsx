import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { TaskLinks } from '@/components/TaskLinks';

describe('任务详情转存链接', () => {
  it('原分享带上访问码，保存目录保留完整编号，新窗口不传来源', () => {
    const html = renderToStaticMarkup(
      <TaskLinks parsed={{ share_code: 'sw123', receive_code: 'a5D1' }} cid="1234567890123456789" />,
    );
    expect(html).toContain('href="https://115.com/s/sw123?password=a5D1"');
    expect(html).toContain('href="https://115.com/?cid=1234567890123456789&amp;offset=0&amp;mode=wangpan"');
    expect(html.match(/target="_blank" rel="noopener noreferrer"/g)).toHaveLength(2);
    expect(html).toContain('复制分享链接');
  });

  it('未转存也可以打开无访问码的分享', () => {
    const html = renderToStaticMarkup(<TaskLinks parsed={{ share_code: 'sw123' }} />);
    expect(html).toContain('href="https://115.com/s/sw123"');
    expect(html).not.toContain('保存目录');
  });

  it('离线下载只有目录时不生成分享链接', () => {
    const html = renderToStaticMarkup(<TaskLinks parsed={{ share_code: null }} cid="42" />);
    expect(html).toContain('打开 115 保存目录');
    expect(html).not.toContain('原分享');
  });

  it('无有效链接时不显示入口', () => {
    expect(renderToStaticMarkup(<TaskLinks parsed={null} />)).toBe('');
    expect(renderToStaticMarkup(<TaskLinks parsed={{ share_code: '../other' }} cid="1&cid=2" />)).toBe('');
  });
});
