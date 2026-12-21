# Mapa de melhorias — Smart Control

Atualizado em 2026-12-09. Produção: **v0.8.0** (CT180074). Última versão publicada: **v0.8.1**. Próxima: **v0.9.0** (criação de empresas + Assistente de IA), em preparação.

Legenda de situação: ✅ pronto · 🔄 em andamento · ⏳ aguardando decisão · 📋 a fazer · ⏸ adiado

## 1. Pendências imediatas

| # | Item | Situação | Observações |
|---|---|---|---|
| 1.1 | Deploy da v0.8.1 (recolher/expandir funis no menu) | ➡️ | Vai junto no deploy da v0.9.0 |
| 1.2 | Demais ajustes vistos no preview | ⏳ | Só "recolher funis" foi listado até agora |

## J. Jornada do cliente (do site até o CRM pronto)

Objetivo: o comprador contrata no site da BRBots e recebe o Smart Control pronto, sem ninguém da equipe configurar nada à mão.

```
Site BRBots → pagamento → cria a empresa (banco) → e-mail "crie sua senha" → acesso → IA de apoio
```

| # | Etapa | Situação | O que já existe hoje | O que falta |
|---|---|---|---|---|
| J1 | Contratação no site BRBots | ⏸ adiado | Nada no CRM | Formulário/checkout no site e integração com o meio de pagamento |
| J2 | Criação automática da empresa | ✅ v0.9.0 | Comandos manuais no servidor: criar banco e usuário no Postgres, `register-tenant`, migrações e `resume-provisioning` | Juntar tudo num serviço automático, disparado pela compra, com repetição segura se algo falhar no meio |
| J3 | E-mail para o comprador criar a senha | ✅ v0.9.0 | Convite por e-mail com link de definir senha (usado hoje para novos usuários) e SMTP em produção | Usar o mesmo fluxo para o primeiro administrador da empresa nova |
| J4 | Primeiro acesso guiado | 📋 | Tela inicial padrão | Assistente de boas-vindas (dados da empresa, funil, convidar equipe) |
| J5 | Pacotes e funcionalidades por plano | 📋 futuro | Permissões por perfil | Plano por empresa no banco de controle e liberação de módulos conforme o plano |
| J6 | IA de apoio via MCP | ✅ v0.9.0 | Assistente na tela (Claude pela API), endpoint MCP `/mcp/<empresa>` com token pessoal, base de conhecimento em `app/knowledge/pt-BR` | Revisar a base de conhecimento; acompanhar custo e uso |

Decisões (2026-12-07):
- **J1:** pagamento fica para depois. Até lá, a criação da empresa é disparada pela equipe BRBots (comando ou tela interna).
- **J2:** um banco separado por empresa, todos no mesmo servidor Postgres (como hoje).
- **J6:** a IA fica **dentro** do Smart Control (chat na tela). Pode ser uma IA que a BRBots já tem ou uma desenvolvida aqui; a escolha fica em aberto. O MCP e a base de conhecimento servem para qualquer uma das opções.

Andamento de J2 + J3 (branch `ai2/auto-provisioning`, sem versão ainda):
- comando `create-company` e script `create-company.ps1`: cria a role e o banco `sc_<slug>`, guarda o segredo, registra, migra, ativa e envia o e-mail de boas-vindas "Criar minha senha"; rodar de novo retoma de onde parou ou reenvia o e-mail;
- preparação única no servidor: roles `smartcrm_provisioner` e `smartcrm_tenants`, linhas no `pg_hba.conf` e segredo do provisionador (LEIA-ME, seção 10).
- deploy com várias empresas: `initialize-and-test.ps1 -AllTenants` migra todas as empresas ativas ou inativas (se uma falhar, a tarefa web não é trocada) e o novo `backup-databases.ps1` faz o backup de `smartcrm`, `smartcrm_control` e de cada `sc_*`, com conferência e manifesto SHA-256 (LEIA-ME, seções 5.3 e 6).
- **Falta:** deploy da v0.9.0, preparação única no servidor e criar a primeira empresa de teste em produção.

Andamento de J6 (v0.9.0):
- Assistente (botão **✦ Assistente**): conversa em streaming, consulta os dados que o perfil do usuário vê e propõe criar/alterar registros, mover Negócios, observar e converter Leads; nada é gravado sem **Confirmar** (expira em 15 min); não exclui nem muda configurações; ações marcadas "via Assistente" na linha do tempo.
- Decisões de 2026-12-08: Claude pela API da Anthropic (chave no cofre DPAPI do servidor), consultar e alterar com confirmação, todos os usuários.
- Limites: 30 mensagens por minuto por usuário, até 12 passos por pergunta, teto de tokens por conversa; conversas apagadas após 90 dias; uso de tokens guardado por mensagem (base para J5).
- MCP para IAs externas em `/mcp/<empresa>` com o token pessoal (token só leitura vê só as ferramentas de leitura).
- Reforço dos tokens (2026-12-17): validade obrigatória (tokens antigos sem validade vencem 1 ano após a criação) e limite de 2.000 registros lidos por hora por token, com registro na auditoria ao estourar. Depois (2026-12-21): qualquer usuário cria token de escrita, que herda as permissões do perfil do dono registro a registro.
- **Falta:** criar a chave na Console da Anthropic, guardar com `set-anthropic-key.ps1`, `-AiCheck` e Apache com `timeout=300` para `/api/assistant/` (LEIA-ME, seção 5.4).

Ordem: J2 + J3 (criar empresa automática e enviar o e-mail de senha) → J6 (MCP, base de conhecimento e chat na tela) → J4 → J1 (site e pagamento) → J5.

## 2. Roadmap v1.0.0

| # | Item | Situação | Observações |
|---|---|---|---|
| 2.0 | Funis no menu e campos personalizados | ✅ | v0.7.0 |
| 2.1 | Renomear para Smart Control | ✅ | v0.8.0 |
| 2.2 | Equipes e escopo de registros (meus / equipe / todos) | ✅ | v0.8.0 |
| 2.3 | API REST v1 com tokens pessoais | ✅ | v0.8.0 |
| 2.4 | Tokens de aplicação (agem em nome de outros usuários) | ⏳ | Existe integração que precise disso hoje? |
| 2.5 | Automações em Python a partir do git do cliente | ⏳ | Definir quem escreve (BRBots ou cliente) e onde roda (mesmo servidor ou separado) |
| 2.6 | Documento formal do escopo da v1.0.0 | 📋 | Depois das decisões de 2.4 e 2.5 |

## 3. Módulos futuros (após janeiro/2027)

| # | Item | Situação |
|---|---|---|
| 3.1 | Faturamento com NF | 📋 |
| 3.2 | Financeiro | 📋 |
| 3.3 | Caixa | 📋 |

## 4. Melhorias técnicas sugeridas

| # | Item | Situação | Por quê |
|---|---|---|---|
| 4.1 | Webhooks de saída na API (negócio mudou de etapa, lead entrou etc.) | 📋 | Resolve muitas integrações antes das automações |
| 4.2 | Página de documentação da API dentro do sistema | 📋 | Facilita quem integra |
| 4.3 | Script único de deploy (backup + instalação) | 📋 | Menos passos manuais e menos erros |
| 4.4 | Dividir o `index.html` em partes | 📋 | Mudanças futuras mais rápidas e seguras |

## Ordem de trabalho

1. Deploy da v0.9.0 (inclui v0.8.1, J2 + J3 e J6)
2. J4: primeiro acesso guiado
4. _(demais itens a definir)_
