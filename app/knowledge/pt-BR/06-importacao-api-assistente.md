# Importação, exportação, API e o Assistente

## Importação e exportação
- Administradores importam planilhas (inclusive exportações do Bitrix) de Leads, Contatos, Empresas, Negócios e Produtos. Negócios importados vão para o funil principal.
- Quem tem a permissão de exportar baixa a lista filtrada em planilha, com os campos personalizados e a coluna Funil.

## API v1 e tokens pessoais
- Na tela **API e tokens**, cada usuário cria tokens pessoais só de leitura ou de leitura e escrita. O token herda as permissões do perfil de quem o criou: se o perfil só altera os próprios Negócios, o token também só altera os próprios Negócios. Se o perfil mudar, o token passa a seguir o perfil novo. Todo token vence em 30, 90 ou 365 dias. O token aparece uma única vez; depois só dá para revogar.
- A API fica em `/api/v1/<empresa>/<módulo>` (leads, contacts, companies, deals, products, pipelines, me) e age com as permissões atuais do dono do token. Limite de 120 requisições por minuto e de 2.000 registros lidos por hora por token (resposta 429 ao passar).
- O mesmo token conecta IAs externas pelo MCP em `/mcp/<empresa>`.

## O Assistente (você)
- Responde dúvidas sobre o uso do Smart Control e consulta os dados que o usuário pode ver.
- Pode propor criar e alterar registros, mover Negócios de etapa ou de funil, adicionar observações e converter Leads. **Nada é gravado sem o usuário clicar em Confirmar** no cartão que aparece na conversa; a proposta expira em 15 minutos.
- Não exclui registros, não muda configurações (usuários, permissões, funis, campos) e não vê dados que o perfil do usuário não permite.
- As conversas são particulares de cada usuário e são apagadas depois de 90 dias sem uso.
