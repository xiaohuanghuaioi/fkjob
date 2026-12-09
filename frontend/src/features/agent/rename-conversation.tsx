import { useRef, useState } from 'react';

import { LoaderCircle } from 'lucide-react';

import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Field, FieldGroup, FieldLabel } from '@/components/ui/field';
import { Input } from '@/components/ui/input';

import type { Conversation } from '@shared/types';

export function RenameConversationDialog({
  conversation,
  pending,
  onClose,
  onRename,
}: {
  conversation: Conversation | null;
  pending: boolean;
  onClose: () => void;
  onRename: (title: string) => Promise<void>;
}) {
  const [title, setTitle] = useState(conversation?.title || '求职会话');
  const submitting = useRef(false);
  const composing = useRef(false);
  const normalized = title.trim().replace(/\s+/g, ' ');
  const submit = async () => {
    if (pending || submitting.current || composing.current || !normalized) return;
    if (normalized === conversation?.title) {
      onClose();
      return;
    }
    submitting.current = true;
    try {
      await onRename(normalized);
    } finally {
      submitting.current = false;
    }
  };
  return (
    <Dialog
      open={!!conversation}
      onOpenChange={open => {
        if (!open && !pending && !submitting.current) onClose();
      }}
    >
      <DialogContent showCloseButton={!pending} initialFocus={true}>
        <DialogHeader>
          <DialogTitle>重命名对话</DialogTitle>
          <DialogDescription>为这段对话设置一个便于查找的标题。</DialogDescription>
        </DialogHeader>
        <form
          className="flex flex-col gap-4"
          onSubmit={event => {
            event.preventDefault();
            void submit();
          }}
        >
          <FieldGroup>
            <Field data-disabled={pending || undefined}>
              <FieldLabel htmlFor="conversation-title">对话标题</FieldLabel>
              <Input
                id="conversation-title"
                value={title}
                maxLength={120}
                disabled={pending}
                autoComplete="off"
                onChange={event => setTitle(event.target.value)}
                onFocus={event => event.target.select()}
                onCompositionStart={() => {
                  composing.current = true;
                }}
                onCompositionEnd={() => {
                  composing.current = false;
                }}
                onKeyDown={event => {
                  if (
                    event.key === 'Enter' &&
                    (composing.current ||
                      event.nativeEvent.isComposing ||
                      event.keyCode === 229)
                  )
                    event.preventDefault();
                }}
              />
            </Field>
          </FieldGroup>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={pending}
              onClick={onClose}
            >
              取消
            </Button>
            <Button type="submit" disabled={pending || !normalized}>
              {pending ? (
                <LoaderCircle data-icon="inline-start" className="animate-spin" />
              ) : null}
              {pending ? '正在保存…' : '保存'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
