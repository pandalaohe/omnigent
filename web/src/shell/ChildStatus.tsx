import type { ComponentType, SVGProps } from "react";
import {
  ArrowUpToLineIcon as ArrowUpToLine,
  CheckIcon as Check,
  CircleAlertIcon as CircleAlert,
  CircleHelpIcon as CircleHelp,
  CoffeeIcon as Coffee,
  FlaskConicalIcon as FlaskConical,
  HourglassIcon as Hourglass,
  LoaderCircleIcon as LoaderCircle,
  MessagesSquareIcon as MessagesSquare,
  UnplugIcon as Unplug,
} from "lucide-react";

import { uiLanguage } from "@/lib/uiLanguage";
import { cn } from "@/lib/utils";

import type { ChildSessionDisplayActivity } from "@/hooks/useChildSessions";

export type ChildActivity = ChildSessionDisplayActivity["state"];

export interface ChildStatusOptions {
  test?: ChildSessionDisplayActivity["test"];
  ahead?: number | null;
  needsResponse?: boolean;
}

export interface ChildStatusCopy {
  label: string;
  details: string;
}

type SupportedLanguage = "en" | "zh-CN" | "ja" | "ko";

const STATUS_COPY: Record<ChildActivity, Record<SupportedLanguage, ChildStatusCopy>> = {
  working: {
    en: { label: "Working", details: "Active work" },
    "zh-CN": { label: "执行中", details: "正在处理当前任务" },
    ja: { label: "実行中", details: "作業中" },
    ko: { label: "실행 중", details: "작업 중" },
  },
  "test-queued": {
    en: { label: "Tests queued", details: "Waiting on tests" },
    "zh-CN": { label: "测试排队", details: "等待空闲执行位" },
    ja: { label: "テスト待機", details: "テスト待ち" },
    ko: { label: "테스트 대기", details: "테스트 대기 중" },
  },
  testing: {
    en: { label: "Testing", details: "Tests running" },
    "zh-CN": { label: "测试中", details: "测试已开跑，等待结果" },
    ja: { label: "テスト中", details: "テスト実行中" },
    ko: { label: "테스트 중", details: "테스트 실행 중" },
  },
  parent: {
    en: { label: "Parent reply", details: "Waiting for parent" },
    "zh-CN": { label: "等母会话", details: "等母会话答复后继续" },
    ja: { label: "母待ち", details: "親の返信待ち" },
    ko: { label: "상위 세션 대기", details: "상위 세션 응답 대기" },
  },
  peer: {
    en: { label: "Peer reply", details: "Waiting for another session" },
    "zh-CN": { label: "等其他会话", details: "等待另一会话返回结果" },
    ja: { label: "他セッション待ち", details: "他セッション待ち" },
    ko: { label: "다른 세션 대기", details: "다른 세션 대기 중" },
  },
  awaiting: {
    en: { label: "Needs response", details: "Waiting for your reply" },
    "zh-CN": { label: "等你回复", details: "有问题或审批需要处理" },
    ja: { label: "返信待ち", details: "返信待ち" },
    ko: { label: "답장 대기", details: "답장 필요" },
  },
  idle: {
    en: { label: "Idle", details: "No active work" },
    "zh-CN": { label: "空闲", details: "暂无活动" },
    ja: { label: "アイドル", details: "進行中の作業なし" },
    ko: { label: "유휴", details: "진행 중인 작업 없음" },
  },
  failed: {
    en: { label: "Failed", details: "Stopped with an error" },
    "zh-CN": { label: "异常停止", details: "因错误停止" },
    ja: { label: "異常停止", details: "エラーで停止" },
    ko: { label: "비정상 종료", details: "오류로 중지됨" },
  },
  done: {
    en: { label: "Done", details: "Work finished" },
    "zh-CN": { label: "已完成", details: "结果已交付" },
    ja: { label: "完了", details: "作業完了" },
    ko: { label: "완료", details: "작업 완료" },
  },
  launching: {
    en: { label: "Launching", details: "Starting up" },
    "zh-CN": { label: "启动中", details: "正在启动" },
    ja: { label: "起動中", details: "起動中" },
    ko: { label: "시작 중", details: "시작 중" },
  },
  disconnected: {
    en: { label: "Disconnected", details: "Connection lost" },
    "zh-CN": { label: "已断开", details: "连接已丢失" },
    ja: { label: "切断", details: "接続切れ" },
    ko: { label: "연결 끊김", details: "연결 손실" },
  },
  unverified: {
    en: { label: "Unverified", details: "Status unconfirmed" },
    "zh-CN": { label: "状态待确认", details: "原因待确认" },
    ja: { label: "未確認", details: "状態未確認" },
    ko: { label: "확인되지 않음", details: "상태 확인 필요" },
  },
  cancelled: {
    en: { label: "Cancelled", details: "Work cancelled" },
    "zh-CN": { label: "已取消", details: "工作已取消" },
    ja: { label: "キャンセル済み", details: "キャンセル済み" },
    ko: { label: "취소됨", details: "작업 취소됨" },
  },
  waiting: {
    en: { label: "Waiting", details: "Reason pending" },
    "zh-CN": { label: "等待中", details: "正在等待，原因待确认" },
    ja: { label: "待機中", details: "理由不明" },
    ko: { label: "대기 중", details: "사유 확인 필요" },
  },
  pending: {
    en: { label: "Reply pending", details: "Reply awaiting handling" },
    "zh-CN": { label: "待处理", details: "回复等待处理" },
    ja: { label: "対応待ち", details: "返信の対応待ち" },
    ko: { label: "처리 대기", details: "답장 처리 대기" },
  },
  queued: {
    en: { label: "Queued", details: "Queued to run" },
    "zh-CN": { label: "排队中", details: "等待运行" },
    ja: { label: "待機列", details: "実行待ち" },
    ko: { label: "대기열", details: "실행 대기" },
  },
};

interface ParallelCopy {
  needsResponse: string;
  testQueued: string;
  testRunning: string;
  testWaiting: string;
  ahead: (count: number) => string;
}

const PARALLEL_COPY: Record<SupportedLanguage, ParallelCopy> = {
  en: {
    needsResponse: "Needs response",
    testQueued: "Tests queued",
    testRunning: "Tests running",
    testWaiting: "Waiting on tests",
    ahead: (count) => ` · #${count} ahead`,
  },
  "zh-CN": {
    needsResponse: "需回复",
    testQueued: "测试排队",
    testRunning: "测试中",
    testWaiting: "等测试结果",
    ahead: (count) => ` · 前方 ${count} 项`,
  },
  ja: {
    needsResponse: "返信必要",
    testQueued: "テスト待ち",
    testRunning: "テスト中",
    testWaiting: "テスト待ち",
    ahead: (count) => ` · 前 #${count}`,
  },
  ko: {
    needsResponse: "답장 필요",
    testQueued: "테스트 대기",
    testRunning: "테스트 중",
    testWaiting: "테스트 대기",
    ahead: (count) => ` · 앞 #${count}`,
  },
};

function resolveSupportedLanguage(language: string): SupportedLanguage {
  if (language === "zh-CN" || language === "ja" || language === "ko") return language;
  return "en";
}

export function childStatusText(
  activity: ChildActivity,
  language: string = uiLanguage,
  options?: ChildStatusOptions,
): ChildStatusCopy {
  const resolved = resolveSupportedLanguage(language);
  const copy = STATUS_COPY[activity][resolved];
  let details = copy.details;
  if (activity === "waiting" && options?.test === "waiting") {
    details = PARALLEL_COPY[resolved].testWaiting;
  }
  if (activity === "working") {
    const parallel = PARALLEL_COPY[resolved];
    const parts: string[] = [];
    if (options?.needsResponse) parts.push(parallel.needsResponse);
    if (options?.test === "queued") parts.push(parallel.testQueued);
    else if (options?.test === "running") parts.push(parallel.testRunning);
    else if (options?.test === "waiting") parts.push(parallel.testWaiting);
    if (parts.length === 0) parts.push(copy.details);
    details = parts.join(" · ");
  }
  if (options?.ahead != null && Number.isFinite(options.ahead)) {
    details = `${details}${PARALLEL_COPY[resolved].ahead(options.ahead)}`;
  }
  return { label: copy.label, details };
}

const STATUS_TONE: Record<ChildActivity, string> = {
  working: "text-[#1d6fb8] dark:text-[#87c4ff]",
  "test-queued": "text-[#6a4fd0] dark:text-[#c6b6ff]",
  testing: "text-[#087f78] dark:text-[#53e0d6]",
  parent: "text-[#a63c9d] dark:text-[#f4aff0]",
  peer: "text-[#b2531c] dark:text-[#ffaf82]",
  awaiting: "text-[#8a5a00] dark:text-[#ffcf53]",
  idle: "text-[#5f6f80] dark:text-[#b6c3d2]",
  failed: "text-[#c03631] dark:text-[#ff918d]",
  done: "text-[#087a55] dark:text-[#65deae]",
  launching: "text-[#1d6fb8] dark:text-[#87c4ff]",
  disconnected: "text-[#5f6f80] dark:text-[#b6c3d2]",
  unverified: "text-[#5f6f80] dark:text-[#b6c3d2]",
  cancelled: "text-[#5f6f80] dark:text-[#b6c3d2]",
  waiting: "text-[#5f6f80] dark:text-[#b6c3d2]",
  pending: "text-[#5f6f80] dark:text-[#b6c3d2]",
  queued: "text-[#5f6f80] dark:text-[#b6c3d2]",
};

export function childStatusTone(activity: ChildActivity): string {
  return STATUS_TONE[activity];
}

type StatusIcon = ComponentType<SVGProps<SVGSVGElement>>;

const STATUS_ICON: Record<ChildActivity, StatusIcon> = {
  working: LoaderCircle,
  "test-queued": Hourglass,
  testing: FlaskConical,
  parent: ArrowUpToLine,
  peer: MessagesSquare,
  awaiting: CircleHelp,
  idle: Coffee,
  failed: CircleAlert,
  done: Check,
  launching: LoaderCircle,
  disconnected: Unplug,
  unverified: CircleHelp,
  cancelled: CircleAlert,
  waiting: CircleHelp,
  pending: MessagesSquare,
  queued: Hourglass,
};

export function ChildStatusIcon({
  activity,
  className,
}: {
  activity: ChildActivity;
  className?: string;
}) {
  const Icon = STATUS_ICON[activity];
  return (
    <Icon
      aria-hidden="true"
      strokeWidth={2.1}
      className={cn("size-3.5", activity === "working" && "motion-safe:animate-spin", className)}
    />
  );
}

export function StatusAvatar({
  activity,
  label,
  details,
}: {
  activity: ChildActivity;
  label: string;
  details?: string;
}) {
  const title = details ? `${label}: ${details}` : label;
  return (
    <span
      role="img"
      aria-label={title}
      title={title}
      data-testid="subagent-status-avatar"
      data-activity={activity}
      className={cn(
        "flex size-6 shrink-0 items-center justify-center rounded-md bg-current/13",
        childStatusTone(activity),
      )}
    >
      <ChildStatusIcon activity={activity} />
    </span>
  );
}
