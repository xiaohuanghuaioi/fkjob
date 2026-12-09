import { useState } from 'react';

import { Button } from '@/components/ui/button';
import { api } from '@/lib/api';

export function LiepinSetup() {
  const [status, setStatus] = useState('');
  const [copying, setCopying] = useState(false);

  const copy = async () => {
    setCopying(true);
    try {
      const { token } = await api<{ token: string }>('/bridge/pairing');
      await navigator.clipboard.writeText(token);
      setStatus('已复制。请粘贴到 FKJOB 浏览器扩展。');
    } catch {
      setStatus('复制失败，请检查工作台连接和浏览器的剪贴板权限。');
    } finally {
      setCopying(false);
    }
  };

  return (
    <section className="plugin-about" aria-label="导入猎聘岗位">
      <h2>如何导入</h2>
      <ol className="flex list-decimal flex-col gap-2 pl-5 text-sm">
        <li>
          在 Chrome 扩展程序页开启开发者模式，加载项目的 <code>extension</code>{' '}
          文件夹。已装过 FKJOB 扩展时，点击重新加载即可。
        </li>
        <li>打开猎聘的职位列表或详情，在该标签页点击 FKJOB 扩展。</li>
        <li>首次粘贴配对码，点击「导入当前猎聘页面」，再打开本批岗位。</li>
      </ol>
      <div className="inline-actions">
        <Button variant="outline" disabled={copying} onClick={() => void copy()}>
          {copying ? '正在复制…' : '复制扩展配对码'}
        </Button>
        <span className="muted-note" role="status">
          {status}
        </span>
      </div>
    </section>
  );
}
