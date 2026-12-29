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
  queueReason?: ChildSessionDisplayActivity["queue_reason"];
  background?: boolean;
  target?: string | null;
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
    ja: { label: "他セッション待ち", details: "別のセッションの返信待ち" },
    ko: { label: "다른 세션 대기", details: "다른 세션 대기 중" },
  },
  awaiting: {
    en: { label: "Needs response", details: "Waiting for your reply" },
    "zh-CN": { label: "等你回复", details: "有问题或审批需要处理" },
    ja: { label: "返信待ち", details: "質問または承認の対応待ち" },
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
    en: { label: "Done", details: "Turn delivered" },
    "zh-CN": { label: "已完成", details: "本轮已交付" },
    ja: { label: "完了", details: "このターンを送信済み" },
    ko: { label: "완료", details: "이번 턴 전달됨" },
  },
  launching: {
    en: { label: "Launching", details: "Starting up" },
    "zh-CN": { label: "启动中", details: "正在启动" },
    ja: { label: "起動中", details: "セッションを起動しています" },
    ko: { label: "시작 중", details: "세션을 시작하는 중" },
  },
  disconnected: {
    en: { label: "Disconnected", details: "Connection lost" },
    "zh-CN": { label: "已断开", details: "连接已丢失" },
    ja: { label: "切断", details: "接続切れ" },
    ko: { label: "연결 끊김", details: "연결 손실" },
  },
  unverified: {
    en: { label: "Unverified", details: "Insufficient evidence" },
    "zh-CN": { label: "状态待确认", details: "证据不足" },
    ja: { label: "未確認", details: "根拠不足" },
    ko: { label: "확인되지 않음", details: "근거 부족" },
  },
  cancelled: {
    en: { label: "Cancelled", details: "Work cancelled" },
    "zh-CN": { label: "已取消", details: "工作已取消" },
    ja: { label: "キャンセル済み", details: "作業をキャンセルしました" },
    ko: { label: "취소됨", details: "작업 취소됨" },
  },
  waiting: {
    en: { label: "Waiting", details: "Reason pending" },
    "zh-CN": { label: "等待中", details: "正在等待，原因待确认" },
    ja: { label: "待機中", details: "理由未確認" },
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
  backgroundWork: string;
  queueHostLoad: string;
  queuePoolFull: string;
  queueReleasing: string;
  peerTarget: (name: string) => string;
  ahead: (count: number) => string;
}

const PARALLEL_COPY: Record<SupportedLanguage, ParallelCopy> = {
  en: {
    needsResponse: "Needs response",
    testQueued: "Tests queued",
    testRunning: "Tests running",
    testWaiting: "Waiting on tests",
    backgroundWork: "Background work running",
    queueHostLoad: "Waiting for host capacity",
    queuePoolFull: "Waiting for an available slot",
    queueReleasing: "Starting from queue",
    peerTarget: (name) => `Waiting for ${name}`,
    ahead: (count) => ` · #${count} ahead`,
  },
  "zh-CN": {
    needsResponse: "需回复",
    testQueued: "测试排队",
    testRunning: "测试中",
    testWaiting: "等测试结果",
    backgroundWork: "后台工作运行中",
    queueHostLoad: "等待主机负载回落",
    queuePoolFull: "等待可用槽位",
    queueReleasing: "正在出队启动",
    peerTarget: (name) => `等 ${name} 回复`,
    ahead: (count) => ` · 前方 ${count} 项`,
  },
  ja: {
    needsResponse: "返信必要",
    testQueued: "テスト待ち",
    testRunning: "テスト中",
    testWaiting: "テスト結果待ち",
    backgroundWork: "バックグラウンド作業中",
    queueHostLoad: "ホスト負荷の低下待ち",
    queuePoolFull: "空き枠待ち",
    queueReleasing: "待機列から起動中",
    peerTarget: (name) => `${name} の返信待ち`,
    ahead: (count) => ` · 前 #${count}`,
  },
  ko: {
    needsResponse: "답장 필요",
    testQueued: "테스트 대기",
    testRunning: "테스트 중",
    testWaiting: "테스트 결과 대기 중",
    backgroundWork: "백그라운드 작업 실행 중",
    queueHostLoad: "호스트 부하 완화 대기 중",
    queuePoolFull: "사용 가능한 슬롯 대기 중",
    queueReleasing: "대기열에서 시작 중",
    peerTarget: (name) => `${name} 응답 대기`,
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
  const parallel = PARALLEL_COPY[resolved];
  let details = copy.details;
  if (activity === "waiting") {
    if (options?.test === "waiting") details = parallel.testWaiting;
    else if (options?.background) details = parallel.backgroundWork;
  } else if (activity === "queued") {
    if (options?.queueReason === "host_load") details = parallel.queueHostLoad;
    else if (options?.queueReason === "pool_full") details = parallel.queuePoolFull;
    else if (options?.queueReason === "releasing") details = parallel.queueReleasing;
  } else if (activity === "peer") {
    const target = options?.target?.trim();
    if (target) details = parallel.peerTarget(target);
  }
  if (activity === "working") {
    const parts: string[] = [];
    if (options?.needsResponse) parts.push(parallel.needsResponse);
    if (options?.test === "queued") parts.push(parallel.testQueued);
    else if (options?.test === "running") parts.push(parallel.testRunning);
    else if (options?.test === "waiting") parts.push(parallel.testWaiting);
    if (parts.length === 0) parts.push(copy.details);
    details = parts.join(" · ");
  }
  if (options?.ahead != null && Number.isFinite(options.ahead) && options.ahead >= 0) {
    details = `${details}${parallel.ahead(options.ahead)}`;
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
  const title = details && details !== label ? `${label}: ${details}` : label;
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
