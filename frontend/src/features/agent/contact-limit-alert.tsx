import { CircleAlert } from 'lucide-react';

import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';

import type { ContactLimit } from '@shared/types';

export function ContactLimitAlert({
  limit,
  onRecheck,
  pending,
}: {
  limit?: ContactLimit | null;
  onRecheck?: () => void;
  pending?: boolean;
}) {
  if (!limit) return null;
  return (
    <Alert>
      <CircleAlert />
      <AlertTitle>BOSS 今日沟通已达上限</AlertTitle>
      <AlertDescription>
        <p>{limit.message}</p>
        <p>
          当前账号尚未执行的招呼已停止，岗位和草稿已保留。换号后可重新检测，明天也可重新选择联系。
        </p>
        {onRecheck ? (
          <Button variant="outline" size="sm" disabled={pending} onClick={onRecheck}>
            {pending ? '正在检测…' : '切换账号后重新检测'}
          </Button>
        ) : null}
      </AlertDescription>
    </Alert>
  );
}
