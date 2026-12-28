// Shared approval and plan choices keep their labels inside the available card width.
export const MOBILE_CHOICE_LIST_CLASS =
  "mobile-app:flex-col mobile-app:flex-nowrap mobile-app:items-stretch";
const MOBILE_CHOICE_LAYOUT_CLASS =
  "mobile-app:h-auto mobile-app:w-full mobile-app:justify-start mobile-app:whitespace-normal mobile-app:[overflow-wrap:anywhere] mobile-app:text-left";
export const MOBILE_CHOICE_CLASS = `mobile-touch-target ${MOBILE_CHOICE_LAYOUT_CLASS}`;

export const MOBILE_APPROVAL_TARGET_CLASS =
  "mobile-app:h-auto mobile-app:min-h-11 mobile-app:min-w-11";
export const MOBILE_APPROVAL_CHOICE_CLASS = `${MOBILE_APPROVAL_TARGET_CLASS} ${MOBILE_CHOICE_LAYOUT_CLASS}`;
