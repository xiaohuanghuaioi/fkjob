import { useRef, useState } from 'react';

import { useQuery } from '@tanstack/react-query';
import { FileText, LibraryBig, Trash2, Upload } from 'lucide-react';

import { Alert, AlertDescription } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from '@/components/ui/empty';
import { Skeleton } from '@/components/ui/skeleton';
import { toast } from '@/components/ui/toast';
import { api } from '@/lib/api';

import type { Act } from './use-agent';

export interface LibraryDocument {
  id: string;
  filename: string;
  title: string;
  origin: 'imported';
  source: string;
  content: string;
  hash: string;
}

async function importFile(file: File) {
  if (!file.name.toLowerCase().endsWith('.md')) {
    throw new Error('仅支持 Markdown 文件');
  }
  if (file.size > 8 * 1024 * 1024) {
    throw new Error('单份资料不能超过 8 MB');
  }
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = '';
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return api<LibraryDocument>('/library', {
    filename: file.name,
    fileData: btoa(binary),
  });
}

export function LibraryPage({ act, pending }: { act: Act; pending: boolean }) {
  const [selected, setSelected] = useState<string | null>(null);
  const [uploading, setUploading] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const library = useQuery({
    queryKey: ['library'],
    queryFn: ({ signal }) =>
      api<{ documents: LibraryDocument[] }>('/library', undefined, 'GET', signal),
    retry: false,
  });
  const documents = library.data?.documents ?? [];
  const document = documents.find(doc => doc.id === selected) ?? documents[0];
  const busy = pending || uploading;
  const upload = async (files: File[]) => {
    setUploading(true);
    const imported: LibraryDocument[] = [];
    const failures: string[] = [];
    try {
      for (const file of files) {
        try {
          imported.push(await importFile(file));
        } catch (error) {
          const message = error instanceof Error ? error.message : '导入失败';
          failures.push(`${file.name}：${message}`);
        }
      }
      if (imported.length) {
        setSelected(imported[0].id);
        await library.refetch();
      }
      toast.add({
        type: failures.length ? 'error' : 'success',
        title: failures.length
          ? `导入成功 ${imported.length} 份，失败 ${failures.length} 份`
          : `已导入 ${imported.length} 份资料`,
        description: failures[0],
      });
    } finally {
      setUploading(false);
    }
  };
  const removeDocument = async () => {
    if (!document) return;
    const result = await act('/library/' + document.id, {}, '资料已移除', 'DELETE');
    if (result) {
      setDeleting(false);
      setSelected(null);
      await library.refetch();
    }
  };
  return (
    <div className="library-scroll">
      <div className="library-container">
        <div className="library-heading">
          <div>
            <h1>资料库</h1>
            <p className="text-muted-foreground text-sm">
              导入简历或项目资料，用于岗位分析、招呼和定向简历。
            </p>
          </div>
          <Button disabled={busy} onClick={() => input.current?.click()}>
            <Upload data-icon="inline-start" />
            {uploading ? '正在导入…' : '导入资料'}
          </Button>
          <input
            ref={input}
            type="file"
            className="sr-only"
            aria-label="选择资料文件"
            accept=".md"
            multiple
            disabled={busy}
            onChange={e => {
              const files = Array.from(e.currentTarget.files ?? []);
              e.currentTarget.value = '';
              if (files.length) void upload(files);
            }}
          />
        </div>
        <div className="library-toolbar">
          <div className="flex items-center gap-2">
            <LibraryBig />
            <span>
              {library.isSuccess ? `${documents.length} 份资料` : '已导入资料'}
            </span>
          </div>
        </div>
        {library.isError ? (
          <Alert variant="destructive">
            <AlertDescription>
              暂时无法获取已上传的资料，请检查资料库后端服务。
            </AlertDescription>
          </Alert>
        ) : null}
        {library.isPending ? (
          <Skeleton className="h-72 w-full" />
        ) : library.isError ? null : (
          <div className={documents.length ? 'library-layout' : undefined}>
            <aside className="library-list" aria-label="资料列表">
              {documents.map(doc => (
                <Button
                  key={doc.id}
                  variant="ghost"
                  className="library-item"
                  aria-current={doc.id === document?.id ? 'page' : undefined}
                  onClick={() => setSelected(doc.id)}
                >
                  <FileText data-icon="inline-start" />
                  <span className="truncate">{doc.filename}</span>
                </Button>
              ))}
              {!documents.length ? (
                <Empty>
                  <EmptyHeader>
                    <EmptyMedia variant="icon">
                      <LibraryBig />
                    </EmptyMedia>
                    <EmptyTitle>还没有资料</EmptyTitle>
                    <EmptyDescription>
                      仅支持 Markdown 文件，请导入资料。
                    </EmptyDescription>
                  </EmptyHeader>
                </Empty>
              ) : null}
            </aside>
            {document ? (
              <section className="library-detail" aria-label="资料详情">
                <div className="library-heading">
                  <div className="min-w-0">
                    <h2 className="wrap-anywhere">{document.filename}</h2>
                  </div>
                  <Button
                    size="icon"
                    variant="ghost"
                    disabled={busy}
                    aria-label="移除资料"
                    onClick={() => setDeleting(true)}
                  >
                    <Trash2 />
                  </Button>
                </div>
                <pre key={document.id} className="library-source" tabIndex={0}>
                  {document.content}
                </pre>
              </section>
            ) : null}
          </div>
        )}
      </div>
      <Dialog open={deleting} onOpenChange={setDeleting}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>移除这份资料？</DialogTitle>
            <DialogDescription>后续生成将不再使用这份资料。</DialogDescription>
          </DialogHeader>
          <Button
            variant="destructive"
            disabled={busy}
            onClick={() => void removeDocument()}
          >
            确认移除
          </Button>
        </DialogContent>
      </Dialog>
    </div>
  );
}
