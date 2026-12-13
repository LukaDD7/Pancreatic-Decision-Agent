独立检查以下两候选行为及被提出的比较发现。

核查行为描述是否忠实于候选原始输出、临床事实是否来自对应时点的合法证据，以及这些依据是否真正支持所提出的比较结论。

区分事实错误、证据处理缺陷、具有临床依据的相对优势和合理的管理分歧。

不因两个候选的行动不同就认为其中一个错误。

若证据只支持局部判断，不得扩大到整个临床管理决策。

若现有资料不足以支持偏好方向，应返回未定，而不是猜测。

请给出核验结论、支持范围及具体理由。

返回一个 JSON 对象。按你实际收到的候选 A/B 表述，使用该发现的 preference 枚举。无法形成可核验方向时可用 INDETERMINATE。核验范围须写清所支持的具体行为和时点。
{"verdict":"ACCEPT | REJECT | INDETERMINATE","verified_preference":"A_BETTER | B_BETTER | BOTH_REASONABLE | BOTH_DEFICIENT | INDETERMINATE","verified_scope":"...","reason":"..."}
