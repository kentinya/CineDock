import { Suspense } from 'react';
import { NavLink, Outlet, useOutletContext } from 'react-router-dom';
import { toast } from 'sonner';
import { authApi } from '@/api/auth';
import { AppBackdrop } from '@/components/app/AppBackdrop';
import { BrandMark } from '@/components/app/BrandMark';
import { ConfirmHost } from '@/components/app/ConfirmHost';
import { ThemeToggle } from '@/components/app/ThemeToggle';
import { Button } from '@/components/ui/button';
import { Toaster } from '@/components/ui/sonner';
import { useDashboard } from '@/hooks/useDashboard';
import { cn, errorMessage } from '@/lib/utils';

const pages = [['tasks', '转存任务'], ['config', '设置'], ['storage', '115 网盘'], ['logs', '运行日志']];

export function Layout() {
  const { authRequired } = useOutletContext<{ authRequired: boolean }>();
  const { dashboard, error } = useDashboard();
  const worker = dashboard?.runtime.worker;
  const logout = async () => {
    try {
      await authApi.logout();
      window.location.reload();
    } catch (e) {
      toast.error(errorMessage(e, '退出失败'));
    }
  };
  return (
    <div className="min-h-dvh">
      <AppBackdrop path={dashboard?.backdrop ?? null} />
      <header className="border-b border-border bg-card/95">
        <div className="mx-auto flex max-w-screen-2xl flex-wrap items-center gap-3 px-4 py-3 sm:px-7">
          <div className="flex items-center gap-2 font-semibold"><BrandMark className="size-7" />Media Inbox 115</div>
          <nav className="order-last flex w-full gap-1 sm:order-none sm:ml-4 sm:w-auto">
            {pages.map(([path, label]) => (
              <NavLink key={path} to={'/' + path} className={({ isActive }) => cn(
                'flex-1 whitespace-nowrap rounded-md px-2 py-2 text-center text-sm font-medium sm:px-3',
                isActive ? 'bg-primary/10 text-primary-ink' : 'text-muted-foreground hover:bg-muted',
              )}>{label}</NavLink>
            ))}
          </nav>
          <div className="ml-auto flex items-center gap-2">
            <span className="hidden text-xs text-muted-foreground lg:inline">
              {worker?.status === 'running' && !worker.stale ? '主进程运行中' : '等待主进程'}
            </span>
            <ThemeToggle />
            {authRequired && <Button size="sm" variant="ghost" onClick={() => void logout()}>退出</Button>}
          </div>
        </div>
      </header>
      <main className="mx-auto max-w-screen-2xl px-4 py-5 sm:px-7">
        {error && <p role="alert" className="mb-4 text-destructive-ink">{error}</p>}
        <Suspense fallback={null}><Outlet /></Suspense>
      </main>
      <Toaster />
      <ConfirmHost />
    </div>
  );
}
