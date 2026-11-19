export const plugins = [
  {
    id: 'boss',
    name: 'BOSS 直聘',
    mark: 'BOSS',
    keywords: 'boss zhipin 直聘 招聘 找工作',
    summary: '寻找合适的岗位，与招聘方建立联系。',
    description:
      '让 Agent 从你的求职要求出发，搜索岗位、阅读 JD、整理匹配名单，并结合真实经历准备招呼和岗位简历。',
    kind: 'browser',
    website: 'https://www.zhipin.com/',
    capabilities: [
      [
        '搜索与筛选',
        '按城市、方向和薪资收集岗位，阅读完整 JD，给出有经历依据的匹配理由。',
      ],
      [
        '联系与回复',
        '核对名单后联系招聘方，读取关联会话的回复，并识别索要简历的消息。',
      ],
      ['岗位简历', '从你确认过的经历中整理岗位简历，预览后可投递到对应会话。'],
    ],
    prompts: [
      '帮我找上海 22-30K 的前端工程师岗位，不要外包，最多 150 位招聘方',
      '找上海 25-35K 的全栈工程师，优先 AI 和 Agent 方向，不要外包',
      '帮我找上海 22-30K 的 React 前端岗位，优先需要 TypeScript 的团队',
    ],
  },
] as const;

export type JobPlugin = (typeof plugins)[number];
