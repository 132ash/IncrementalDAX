curl https://llm-epcc.com/v1/chat/completions \
  -H "Authorization: Bearer $NEW_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
       "model": "deepseek-v4-flash",
       "messages": [
         {
           "role": "user",
           "content": "Explain quantum entanglement in one paragraph."
         }
       ],
       "temperature": 0.7
     }'
替换 <YOUR_API_KEY> 替换为令牌设置中的 API Key。

from openai import OpenAI

client = OpenAI(
    base_url="https://llm-epcc.com/v1",
    api_key="<YOUR_API_KEY>",
)

completion = client.chat.completions.create(
    model="deepseek-v4-flash",
    messages=[
        {"role": "user", "content": "Explain quantum entanglement in one paragraph."}
    ],
)

print(completion.choices[0].message.content)

身份验证
所有请求必须携带 Authorization: Bearer <TOKEN> 请求头。Anthropic 格式的端点也接受 x-api-key 请求头。

在「令牌」页面生成 API Key，可以按模型、分组、IP、速率等维度精细化授权。

支持的参数
参数	类型	默认值 / 范围	说明信息
temperature
number
=
1
0 ~ 2
采样温度；越低越稳定
top_p
number
=
1
0 ~ 1
核采样累计概率
max_tokens
integer
>= 1
响应中最大 token 数
frequency_penalty
number
=
0
-2 ~ 2
惩罚高频 token 的重复出现
presence_penalty
number
=
0
-2 ~ 2
鼓励引入新话题
stop
array
—
最多 4 个停止生成的字符串
seed
integer
—
尽量保证可复现的采样种子
n
integer
=
1
>= 1
生成的候选条数
stream
boolean
=
false
通过 SSE 流式返回 token
response_format
object
—
强制输出 JSON 对象或符合 Schema 的结果
tools
array
—
模型可调用的工具 / 函数声明
tool_choice
string
auto
none
required
工具选择策略或具体工具名
logprobs
boolean
=
false
返回每个 token 的对数概率
top_logprobs
integer
0 ~ 20
每个 token 返回的 top 概率数量
logit_bias
object
—
按 token 的 logit 偏置映射
user
string
—
用于风险审计的终端用户标识
速率限制
分组	RPM	TPM	RPD
default
680
270K
14K
RPM = 每分钟请求数，TPM = 每分钟 token 数，RPD = 每日请求数。限制按令牌分组生效。