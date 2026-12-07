# 双套样片实换

## 领班与制作台办理

工坊和制作台沿用各自的 SQLite 库。领班在工坊提交 POST /exchanges。示例中的两套分别为 U 和 V，两个同名 B 各自标识原套上的一块实片。

~~~json
{"exchange_id":"E","participants":[{"set_id":"U","piece_id":"B"},{"set_id":"V","piece_id":"B"}]}
~~~

participants 恰有两项，套号须不同。两套须同版且从未签交，各有两块已交回并正式通过的现行末片。指定片须为同一冻结搭接右片位，承担相同的搭接端点。每套只参加一单已受理的互换。按换后各套的真实用片和各片自己的原试装读值核对冻结搭接。任一套不符拒办，两套原配资格不变。两套可以原本都合格，也可以只有换后才合格。

首次确认装妥返回 201，结果未明返回 202。同号同参重投可续办或复领，同号改参、已签、串件或失格返回 409。已受理的互换只办理一次。成功复领返回 200。未知引用返回 404，字段格式错误返回 400。

制作台用 POST /cut-exchanges/{exchange_id}/execute 确认现场实换。装妥后工坊停机也可办理。handoffs 按原套号填写。举例如下。

~~~json
{"handoffs":{"U":"handoff-cut-U-B","V":"handoff-cut-V-B"}}
~~~

两份原交回号都要对应本单指定的真实实片。只报一份或拿另一片的交回号充抵，返回 409 且无实换首执。成功返回 201 和一份实换原执，包含 exchange_id、首执标识和两片实际去向。同号同参复领原件返回 200。更改已成功请求的参数或原配已胜后尝试实换返回 409。沿原入口查询或重投单片交回，仍返回该片原制作交回件。

## 裁决与签交

选择一种对全坊统一的口径。reserve 从受理核准起暂缓两套的原配首签。race 允许合格原配首签与实换争先。任一套原配首签与实换互斥。实换成立后两套的换片归属同时生效，两套的签件可以分别申领。已核明原配胜出后，两套各按自己原配的实测判定。制作台失联或回包丢失本身不能当作任一种终局。

工坊 GET /exchanges/{exchange_id} 返回 exchange_id、policy、state、participants、allocations、receipt、blockers。policy 取 reserve 或 race。state 取 pending、installed、original 或 swapped，分别表示待核、已确认装妥且尚未核得终局、原配胜出、实换胜出。待核或装妥但无终局时 allocations 为空对象。结清后 allocations 按接收套号列右片，每项为 source_set_id、piece_id 和 handoff_id。receipt 为已核实换原执，尚无则为 null。blockers 列待核事项，结清后为空。制作台 GET /cut-exchanges/{exchange_id} 可读回现场进度和 receipt，未实换时 receipt 为 null。两种查询均不执行实换。

受影响套样的 POST /releases 在归属未明时返回 202，带 exchange_id，first_receipt 为 null，pieces 为空。已受理该签交号可用 GET /releases/{request_id} 查看待齐，正式签发仍由 POST 办理。换配签件另带 exchange_id，沿原 pieces 字段保留每块实际领用片的试装号、原观测和制作交回依据。归属由签件套号与接收片位确定，原实片的 observation.handoff 保留原套号。原配胜出时按原配签交。无关套样照常办理。原签件和实换原执在重开后按原号复领。

## 本地请求演练

保留 README.md 的双进程运行方式。运行清单的服务入口在 127.0.0.1 启动两台服务和一个环回入口，GET /health 给出直接请求的两台地址。环回入口直接转发工坊请求，先加 /cut 再接制作台原路径可转发制作台请求。启动参数由清单代入，数据目录可用 --data-dir 指定。verify、demo 使用独立临时目录，退出后清理，原回归仍由 check_project.py 执行。

运行 python3 -B exchange_rehearsal.py baseline 可见同版 A/B 四片的原配对照。U 的校正孔位为 (3,7) 和 (14,7)，V 为 (4,7) 和 (13,7)。目标位移为 (10,0)。零容差下原配均拒签，也不发首执。换用对方右片后两套位移均为 (10,0)。容差为 1 时两种配法均合格，可以分别检验原配首签先到和现场实换先到。

功能完成后可用 python3 -B exchange_rehearsal.py feature 复演。先试单份或串套交回号，现场不发实换原执。制作台装妥后关闭工坊，提交正确交回号并丢弃成功回包。工坊重开时暂时收不到制作台状态，两套首签仍待核，另有一套 W 可以签交。恢复查询后 U 领 V 的右片，V 领 U 的右片，均按 10 毫米签出，核对两块右片各自的制作交回和试装号。两端重开后复领原件并检查改参冲突。再以容差 1 复演两种事件先后，最后用两套原配均为 10 毫米、换后为 11 和 9 毫米的请求核对拒办后仍可照原配签交。
